"""Persistent list of withdrawn ("delisted") document ids.

The on-call operator can withdraw an operations manual that turned out to be
wrong.  The list must survive a gateway restart, so every change is written to
a small JSON file *atomically* (temp file + ``os.replace``) before the
in-memory copy is updated.  A failed write therefore leaves both the file and
the active list untouched, and searches keep using the previous list.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import FrozenSet, List, Tuple


class DelistStoreError(Exception):
    """Raised when the withdrawal list cannot be persisted."""


class DelistStore:
    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._ids: List[str] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with self.path.open(encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise DelistStoreError(f"无法读取下架名单 {self.path}: {exc}") from exc
        if not isinstance(data, list) or not all(
            isinstance(item, str) for item in data
        ):
            raise DelistStoreError(f"下架名单文件格式非法: {self.path}")
        seen: set = set()
        deduped: List[str] = []
        for item in data:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        self._ids = deduped

    def list_ids(self) -> List[str]:
        """Return the current withdrawal list in insertion order."""
        with self._lock:
            return list(self._ids)

    def snapshot(self) -> FrozenSet[str]:
        """Immutable snapshot safe to pass to a background task."""
        with self._lock:
            return frozenset(self._ids)

    def add(self, doc_id: str) -> Tuple[bool, List[str]]:
        """Withdraw ``doc_id``.

        Persists first and only then mutates memory, so a write failure keeps
        the previously active list.  Returns ``(added, current_list)`` where
        ``added`` is ``False`` when the id was already withdrawn.
        """
        with self._lock:
            if doc_id in self._ids:
                return False, list(self._ids)
            new_ids = [*self._ids, doc_id]
            try:
                # Persists first; on failure state is left untouched.
                self._persist_locked(new_ids)
            except DelistStoreError:
                raise
            except OSError as exc:
                raise DelistStoreError(
                    f"下架名单保存失败，仍使用原名单: {exc}"
                ) from exc
            self._ids = new_ids
            return True, list(new_ids)

    def _persist_locked(self, ids: List[str]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".delist-", suffix=".tmp", dir=self.path.parent
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(ids, fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            raise DelistStoreError(
                f"下架名单保存失败，仍使用原名单: {exc}"
            ) from exc
