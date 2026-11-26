"""End-to-end tests for the shadow comparison gateway.

The gateway is driven through its real HTTP routes; the two search services are
replaced with an httpx MockTransport so latency and failures can be scripted
deterministically.
"""
import asyncio
import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))

from app.config import Settings  # noqa: E402
from app.delist import DelistStore, DelistStoreError  # noqa: E402
from app.main import create_app  # noqa: E402
from app.search_client import apply_delist  # noqa: E402

DOCS = [
    "DOC-001", "DOC-002", "DOC-003", "DOC-004", "DOC-005",
    "DOC-006", "DOC-007", "DOC-008", "DOC-009", "DOC-010",
]

LEGACY_HOST = "http://legacy.test"
CANDIDATE_HOST = "http://candidate.test"


class FakeSearch:
    """Scriptable stand-in for both search deployments."""

    def __init__(self, doc_ids=None):
        self.candidate_delay = 0.0
        self.candidate_override = None  # callable(query) -> list[str] | Exception
        self.legacy_override = None
        self.calls = []
        self.limits = []
        self.doc_ids = list(doc_ids if doc_ids is not None else DOCS)
        # When set, legacy handling blocks until the event is cleared, letting a
        # test perform a withdrawal while the legacy HTTP call is in flight.
        self.gate = None
        self.legacy_started = threading.Event()

    def _results(self, doc_ids):
        return [{"doc_id": d, "title": d, "score": 1.0} for d in doc_ids]

    def _select(self, q):
        if self.legacy_override is not None:
            return self.legacy_override(q)
        return list(self.doc_ids)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "")
        host = request.url.host
        self.calls.append((host, q, request.url.params.get("delay_ms")))
        self.limits.append((host, int(request.url.params.get("limit", "10"))))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        limit = int(request.url.params.get("limit", "10"))
        if host == "legacy.test":
            if self.gate is not None:
                self.legacy_started.set()
                self.gate.wait(timeout=5)
            outcome = self._select(q)
            if isinstance(outcome, Exception):
                raise outcome
            return httpx.Response(
                200,
                json={"query": q, "results": self._results(outcome[:limit])},
            )
        # candidate
        if self.candidate_delay:
            await asyncio.sleep(self.candidate_delay)
        if self.candidate_override is not None:
            outcome = self.candidate_override(q)
            if isinstance(outcome, Exception):
                raise outcome
            return httpx.Response(
                200,
                json={"query": q, "results": self._results(outcome[:limit])},
            )
        return httpx.Response(
            200,
            json={"query": q, "results": self._results(self.doc_ids[:limit])},
        )


@pytest.fixture
def fake():
    return FakeSearch()


@pytest.fixture
def delist_path(tmp_path):
    return tmp_path / "delist.json"


@pytest.fixture
def app(monkeypatch, fake, delist_path):
    monkeypatch.setenv("LEGACY_SEARCH_URL", LEGACY_HOST)
    monkeypatch.setenv("CANDIDATE_SEARCH_URL", CANDIDATE_HOST)
    monkeypatch.setenv("SHADOW_DEFAULT_DELAY_MS", "0")
    monkeypatch.setenv("SHADOW_TIMEOUT_MS", "2000")
    monkeypatch.setenv("LEGACY_TIMEOUT_MS", "2000")
    transport = httpx.MockTransport(fake.handle)
    store = DelistStore(delist_path)
    application = create_app(
        Settings.from_env(), transport=transport, delist_store=store
    )
    application.state.fake = fake
    application.state.delist_store = store
    application.state.delist_path = delist_path
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def wait_for(client, predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = client.get("/api/state").json()
        if predicate(state):
            return state
        time.sleep(0.02)
    raise AssertionError("condition not reached in time")


def test_initial_round_is_open_and_not_switchable(client):
    state = client.get("/api/state").json()
    assert state["current_round"]["state"] == "open"
    assert state["current_round"]["request_count"] == 0
    assert state["current_round"]["can_switch"] is False
    assert state["max_inflight"] == 4


def test_search_returns_legacy_without_waiting_for_candidate(client, app):
    app.state.fake.candidate_delay = 1.5
    started = time.time()
    res = client.post("/api/search", json={"query": "部署"})
    elapsed = time.time() - started
    assert res.status_code == 200
    body = res.json()
    assert body["legacy"]["doc_ids"] == DOCS
    assert body["shadow"]["launched"] is True
    assert elapsed < 1.0, f"legacy response was blocked for {elapsed:.2f}s"

    state = wait_for(
        client, lambda s: s["current_round"]["counts"]["matched"] == 1
    )
    assert state["current_round"]["can_switch"] is True


def test_mismatch_is_reported_per_rank(client, app):
    reversed_ids = list(reversed(DOCS))
    app.state.fake.candidate_override = lambda q: reversed_ids
    client.post("/api/search", json={"query": "缓存"})
    state = wait_for(
        client, lambda s: s["current_round"]["counts"]["mismatch"] == 1
    )
    record = state["current_round"]["requests"][0]
    assert record["status"] == "mismatch"
    positions = record["comparison"]["positions"]
    assert len(positions) == 10
    assert positions[0]["legacy_doc_id"] == "DOC-001"
    assert positions[0]["candidate_doc_id"] == "DOC-010"
    assert all(not p["match"] for p in positions)
    assert state["current_round"]["can_switch"] is False


def test_cap_of_four_skips_extra_shadows(client, app):
    app.state.fake.candidate_delay = 0.6
    for i in range(7):
        res = client.post("/api/search", json={"query": f"查询{i}"})
        assert res.status_code == 200
        launched = res.json()["shadow"]["launched"]
        assert launched is (i < 4), f"request {i} launched={launched}"

    state = client.get("/api/state").json()
    assert state["inflight"] == 4
    counts = state["current_round"]["counts"]
    assert counts["skipped"] == 3
    assert counts["pending"] == 4

    state = wait_for(
        client,
        lambda s: s["current_round"]["counts"]["matched"] == 4
        and s["inflight"] == 0,
    )
    assert state["current_round"]["counts"]["skipped"] == 3
    assert state["current_round"]["can_switch"] is False


def test_sealed_round_rejects_new_submissions(client):
    rid = client.get("/api/state").json()["current_round_id"]
    sealed = client.post(f"/api/rounds/{rid}/seal").json()
    assert sealed["round"]["state"] == "sealed"
    assert sealed["new_round"]["id"] != rid
    res = client.post("/api/search", json={"query": "部署", "round_id": rid})
    assert res.status_code == 409


def test_late_response_cannot_change_sealed_round(client, app):
    app.state.fake.candidate_delay = 0.5
    rid = client.get("/api/state").json()["current_round_id"]
    res = client.post("/api/search", json={"query": "日志"}).json()
    assert res["shadow"]["status"] == "pending"

    sealed = client.post(f"/api/rounds/{rid}/seal").json()["round"]
    assert sealed["requests"][0]["status"] == "incomplete"
    assert sealed["can_switch"] is False

    def frozen_view(payload):
        return {
            key: payload[key]
            for key in (
                "sealed_at", "state", "requests", "counts", "can_switch", "blockers"
            )
        }

    frozen = json.dumps(frozen_view(sealed), sort_keys=True)

    time.sleep(1.0)  # let the candidate answer arrive late
    after = client.get(f"/api/rounds/{rid}").json()
    assert json.dumps(frozen_view(after), sort_keys=True) == frozen
    assert after["requests"][0]["shadow"]["candidate_doc_ids"] is None


def test_late_response_frees_slot_for_new_round(client, app):
    app.state.fake.candidate_delay = 0.5
    rid = client.get("/api/state").json()["current_round_id"]
    client.post("/api/search", json={"query": "a"})
    sealed = client.post(f"/api/rounds/{rid}/seal").json()
    new_round = sealed["new_round"]
    assert sealed["state"]["inflight"] == 1  # still occupied until it finishes

    # All four slots belong to the sealed round now; new round cannot launch.
    for _ in range(3):
        client.post("/api/search", json={"query": "b"})
    blocked = client.post("/api/search", json={"query": "c"}).json()
    assert blocked["shadow"]["launched"] is False
    assert blocked["shadow"]["status"] == "skipped"

    wait_for(client, lambda s: s["inflight"] == 0)
    launched = client.post("/api/search", json={"query": "d"}).json()
    assert launched["round_id"] == new_round["id"]
    assert launched["shadow"]["launched"] is True


def test_candidate_failure_marks_failed(client, app):
    app.state.fake.candidate_override = lambda q: httpx.ConnectError("boom")
    client.post("/api/search", json={"query": "故障"})
    state = wait_for(
        client, lambda s: s["current_round"]["counts"]["failed"] == 1
    )
    record = state["current_round"]["requests"][0]
    assert record["shadow"]["status"] == "failed"
    assert "无法连接" in record["shadow"]["error"]
    assert state["current_round"]["can_switch"] is False


def test_legacy_failure_is_recorded_and_no_shadow_launched(client, app):
    app.state.fake.legacy_override = lambda q: httpx.ConnectError("down")
    res = client.post("/api/search", json={"query": "坏查询"})
    assert res.status_code == 200
    body = res.json()
    assert body["legacy"]["error"]
    assert body["shadow"]["launched"] is False
    assert body["round"]["requests"][0]["status"] == "failed"
    assert app.state.fake.calls == [
        ("legacy.test", "坏查询", None)
    ]


def test_shadow_delay_is_forwarded_to_candidate(client, app):
    client.post("/api/shadow-delay", json={"delay_ms": 250})
    client.post("/api/search", json={"query": "延迟"})
    wait_for(client, lambda s: s["current_round"]["counts"]["matched"] == 1)
    candidate_calls = [c for c in app.state.fake.calls if c[0] == "candidate.test"]
    assert candidate_calls and candidate_calls[0][2] == "250"


def test_delay_validation(client):
    assert client.post("/api/shadow-delay", json={"delay_ms": -1}).status_code == 422
    assert client.post("/api/shadow-delay", json={"delay_ms": 60001}).status_code == 422


def test_rounds_are_listed_newest_first(client):
    first = client.get("/api/state").json()["current_round_id"]
    client.post("/api/rounds")
    rounds = client.get("/api/rounds").json()["rounds"]
    assert len(rounds) == 2
    assert rounds[0]["id"] != first
    assert rounds[-1]["id"] == first


def test_empty_query_rejected(client):
    assert client.post("/api/search", json={"query": "   "}).status_code == 422
    assert client.post("/api/search", json={"query": ""}).status_code == 422


def test_seal_requires_at_least_one_request_to_switch(client):
    rid = client.get("/api/state").json()["current_round_id"]
    sealed = client.post(f"/api/rounds/{rid}/seal").json()["round"]
    assert sealed["can_switch"] is False
    assert sealed["blockers"] == ["本轮尚无搜索请求，至少需要 1 条"]


def test_index_page_served(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "影子对照网关" in res.text
    assert "运维手册下架" in res.text


# --------------------------------------------------------------- delisting


def test_delist_adds_and_lists_doc_ids(client, delist_path):
    assert client.get("/api/delist").json() == {"delisted_doc_ids": []}
    res = client.post("/api/delist", json={"doc_id": "DOC-027"})
    assert res.status_code == 200
    assert res.json()["added"] is True
    assert res.json()["delisted_doc_ids"] == ["DOC-027"]

    again = client.post("/api/delist", json={"doc_id": "DOC-027"}).json()
    assert again["added"] is False  # idempotent, no duplicate entry

    client.post("/api/delist", json={"doc_id": "DOC-028"})
    state = client.get("/api/state").json()
    assert state["delisted_doc_ids"] == ["DOC-027", "DOC-028"]
    # Persisted as JSON so a fresh process can pick the list up.
    assert json.loads(delist_path.read_text(encoding="utf-8")) == [
        "DOC-027",
        "DOC-028",
    ]


def test_delist_survives_gateway_restart(monkeypatch, fake, delist_path):
    def build():
        transport = httpx.MockTransport(fake.handle)
        return create_app(
            Settings.from_env(),
            transport=transport,
            delist_store=DelistStore(delist_path),
        )

    with TestClient(build()) as first:
        r = first.post("/api/delist", json={"doc_id": "DOC-009"})
        assert r.status_code == 200

    # A brand-new gateway process points at the same withdrawal file.
    with TestClient(build()) as second:
        state = second.get("/api/state").json()
        assert state["delisted_doc_ids"] == ["DOC-009"]


def test_delist_persistence_failure_keeps_previous_list(client, app, monkeypatch):
    client.post("/api/delist", json={"doc_id": "DOC-001"})

    def boom(_ids):
        raise OSError("disk on fire")

    monkeypatch.setattr(app.state.delist_store, "_persist_locked", boom)
    res = client.post("/api/delist", json={"doc_id": "DOC-002"})
    assert res.status_code == 500
    assert "保存失败" in res.json()["detail"]

    # The active list is unchanged and searches still use the old list.
    assert client.get("/api/delist").json() == {"delisted_doc_ids": ["DOC-001"]}
    body = client.post("/api/search", json={"query": "手册"}).json()
    assert "DOC-002" in body["legacy"]["doc_ids"]


def test_search_filters_delisted_and_fills_back_to_ten(client, app):
    # 11 matching docs, ranked; the gateway must be able to top up after
    # removing a withdrawn one.
    ids = [f"DOC-{i:03d}" for i in range(1, 12)]
    app.state.fake.doc_ids = ids
    client.post("/api/delist", json={"doc_id": "DOC-002"})

    # The backend is asked for extra matches (10 + withdrawal count).
    res = client.post("/api/search", json={"query": "手册"})
    assert res.status_code == 200
    body = res.json()
    assert "DOC-002" not in body["legacy"]["doc_ids"]
    expected = ["DOC-001"] + [f"DOC-{i:03d}" for i in range(3, 12)]
    assert body["legacy"]["doc_ids"] == expected  # order preserved, 10 rows
    assert len(body["legacy"]["doc_ids"]) == 10
    # The backend must have been asked for more than 10 so a fill was possible.
    assert ("legacy.test", 11) in app.state.fake.limits


def test_withdrawal_during_legacy_call_is_topped_up(client, app):
    # 12 ranked matches; nothing withdrawn initially, so the first call asks
    # for 10.  A withdrawal racing that in-flight call must trigger one re-fetch
    # (10 + 1 = 11) so the delivered page still contains ten ids.
    ids = [f"DOC-{i:03d}" for i in range(1, 13)]
    app.state.fake.doc_ids = ids
    gate = threading.Event()
    app.state.fake.gate = gate

    result = {}

    def do_search():
        result["body"] = client.post(
            "/api/search", json={"query": "手册"}
        ).json()

    worker = threading.Thread(target=do_search)
    worker.start()
    assert app.state.fake.legacy_started.wait(timeout=3)
    # The legacy HTTP call is blocked here; withdraw a top-ranked manual now,
    # straight through the persistent store (the same path the HTTP route uses).
    added, _ids = app.state.delist_store.add("DOC-001")
    assert added is True
    gate.set()
    worker.join(timeout=5)

    body = result["body"]
    delivered = body["legacy"]["doc_ids"]
    assert "DOC-001" not in delivered
    assert len(delivered) == 10  # backfilled with the 11th match, order kept
    assert delivered == [f"DOC-{i:03d}" for i in range(2, 12)]
    assert body["delisted_doc_ids"] == ["DOC-001"]
    # The retry was sized from the delivery snapshot, not the initial one.
    assert ("legacy.test", 10) in app.state.fake.limits
    assert ("legacy.test", 11) in app.state.fake.limits


def test_shadow_uses_delivery_snapshot_not_later_withdrawals(client, app):
    ids = [f"DOC-{i:03d}" for i in range(1, 13)]
    app.state.fake.doc_ids = ids
    app.state.fake.candidate_delay = 0.8

    client.post("/api/delist", json={"doc_id": "DOC-003"})
    res = client.post("/api/search", json={"query": "运维"}).json()
    delivered = res["legacy"]["doc_ids"]
    assert "DOC-003" not in delivered
    assert len(delivered) == 10
    assert res["delisted_doc_ids"] == ["DOC-003"]

    # Withdraw another manual while the shadow call is still in flight.
    client.post("/api/delist", json={"doc_id": "DOC-007"})
    state = wait_for(
        client, lambda s: s["current_round"]["counts"]["matched"] == 1
    )
    record = state["current_round"]["requests"][0]
    # The shadow comparison reused the delivery snapshot, so it matches the
    # delivered legacy top-10 rather than the newer two-id withdrawal list.
    assert record["status"] == "matched"
    assert record["delisted_doc_ids"] == ["DOC-003"]
    assert "DOC-007" in record["shadow"]["candidate_doc_ids"]


def test_delist_does_not_wait_for_slow_shadow(client, app):
    app.state.fake.candidate_delay = 2.0
    started = time.time()
    client.post("/api/search", json={"query": "部署"})
    delist_res = client.post("/api/delist", json={"doc_id": "DOC-005"})
    elapsed = time.time() - started
    assert delist_res.status_code == 200
    assert elapsed < 1.0, f"delist blocked behind shadow for {elapsed:.2f}s"


def test_delisted_then_sealed_round_detail_stays_readable(client, app):
    app.state.fake.doc_ids = [f"DOC-{i:03d}" for i in range(1, 12)]
    client.post("/api/delist", json={"doc_id": "DOC-001"})
    res = client.post("/api/search", json={"query": "手册"}).json()
    delivered = list(res["legacy"]["doc_ids"])
    assert "DOC-001" not in delivered

    rid = client.get("/api/state").json()["current_round_id"]
    sealed = client.post(f"/api/rounds/{rid}/seal").json()["round"]

    # Withdrawing more manuals later must not rewrite frozen comparisons.
    client.post("/api/delist", json={"doc_id": "DOC-002"})
    frozen = client.get(f"/api/rounds/{rid}").json()
    record = frozen["requests"][0]
    assert record["legacy"]["doc_ids"] == delivered
    assert record["delisted_doc_ids"] == ["DOC-001"]
    assert frozen["state"] == "sealed"


def test_delist_validation(client):
    assert client.post("/api/delist", json={"doc_id": ""}).status_code == 422
    assert client.post("/api/delist", json={"doc_id": "   "}).status_code == 422


def test_apply_delist_preserves_order_and_caps_length():
    payload = {
        "results": [
            {"doc_id": "DOC-001"},
            {"doc_id": "DOC-002"},
            {"doc_id": "DOC-003"},
        ]
    }
    out = apply_delist(payload, frozenset({"DOC-002"}), 10)
    assert [r["doc_id"] for r in out["results"]] == ["DOC-001", "DOC-003"]
    assert out["count"] == 2
    assert out["delisted_count"] == 1

    capped = apply_delist(
        {"results": [{"doc_id": f"DOC-{i:03d}"} for i in range(1, 13)]},
        frozenset({"DOC-001", "DOC-002"}),
        10,
    )
    assert len(capped["results"]) == 10
    assert [r["doc_id"] for r in capped["results"]] == [
        f"DOC-{i:03d}" for i in range(3, 13)
    ]


def test_shared_corpus_has_a_term_hitting_at_least_eleven_manuals():
    data_path = (
        Path(__file__).resolve().parents[1]
        / "services"
        / "search_service"
        / "app"
        / "data"
        / "documents.json"
    )
    docs = json.loads(data_path.read_text(encoding="utf-8"))
    hits = [
        d["doc_id"]
        for d in docs
        if "手册" in d["title"] or "手册" in " ".join(d["tags"])
    ]
    assert len(hits) >= 11
    assert len({d["doc_id"] for d in docs}) == len(docs)  # unique ids


def test_delist_store_raises_on_corrupt_file(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(DelistStoreError):
        DelistStore(path)
