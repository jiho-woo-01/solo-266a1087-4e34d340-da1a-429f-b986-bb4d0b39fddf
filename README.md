# 站内文档搜索 · 影子对照网关

换版前的值班核对工具：同一个搜索词同时打给**旧版**和**新版**搜索服务。
浏览器提交后**立刻拿到旧版响应**，新版请求在后台以「影子」方式发出，结果只用于逐条比对。

```
浏览器 ──► gateway (FastAPI, :8000)
              ├─► legacy-search    :8000  旧版排序，即时应答
              └─► candidate-search :8000  新版排序，可调延迟，影子调用
```

## 启动

```bash
docker compose up --build
```

打开 <http://localhost:8000/>。三个服务：

| 服务 | 宿主端口 | 说明 |
| --- | --- | --- |
| `gateway` | 8000 | 对照网关 + 网页 |
| `legacy-search` | 8101 | 旧版排序算法 |
| `candidate-search` | 8102 | 新版排序算法（compose 中基准延迟 600ms） |

新版延迟可以在网关上随时调整（0–60000ms），对**之后发起**的影子请求生效；
compose 里的 `SEARCH_DELAY_MS` 只是新版服务的基准延迟，网关的调节值会叠加在它之上。

## 使用流程

1. 页面打开时已自动开启第 1 轮；点「开启一轮对照」可随时换成新一轮（旧轮自动封存）。
2. 输入搜索词提交 —— 页面立即显示旧版返回的文档编号顺序，新版在后台比对。
3. 每条请求的状态：**进行中 / 一致 / 不一致 / 失败 / 跳过 / 未完成**。
   前 10 个文档编号按排名逐位并排展示，不一致的行标红。
4. 「封存本轮并另开一轮」把当前轮结果冻结，并立即开启新一轮。
   封存时仍在途的影子请求记为**未完成**，之后到达的响应会被丢弃，不会改动已封存结果。
5. 当本轮**至少 1 条请求且全部一致**时，顶部提示「可以切换」。

## 运维手册下架

发现运维手册有误时，值班员在页面「运维手册下架」区输入文档编号即可下架，
下方实时列出全部已下架编号（也可调 `POST /api/delist`）。

- **持久化**：名单原子写入 `DELIST_PATH`（compose 中为命名卷 `gateway-data`
  里的 `/data/delist.json`），网关重启或重建后自动加载，下架仍然有效。
- **保存失败**：先落盘后改内存；写盘失败时接口返回 500 且内存名单不变，
  搜索继续沿用原名单，不会出现“页面报了下架、实际没生效”的中间状态。
- **过滤与补足**：网关向后端多取 `10 + 当前下架数`（上限 50）条匹配，
  在网关侧按下架名单过滤、保持原排序取前十；若库内还有后续匹配会自动补足十条。
- **不等待慢查询**：下架只是一次本地文件写入，与在途影子请求完全解耦，
  新版再慢也不阻塞下架操作。
- **快照语义**：每次搜索在主路（旧版）交付时冻结一份下架名单，影子查询
  沿用同一份快照做对照；影子在途期间新增的下架不会改写这条请求的对照结果，
  已封存轮次的明细同样保持原样、可随时查阅。


## 规则实现

- **在途上限 4**：所有轮次合计最多 4 个在途影子请求（`MAX_INFLIGHT_SHADOWS`）。
  已达上限时新提交照常拿到旧版响应，但影子请求被跳过，记为**跳过**并计入本轮。
  封存轮次的在途请求仍占用名额，直到它们真正结束（结束后才释放）。
- **迟到响应**：结果写回前检查轮次是否已封存；封存后一律丢弃，只释放名额。
- **切换判定**：只看本轮的请求记录；`null`/空轮次永远不可切换。
- **请求与阈值**：比对固定取前 `COMPARISON_LIMIT`（默认 10）条；超过长度的列表也会逐位标出差异。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 网页 |
| GET | `/api/state` | 当前轮 + 全部轮次摘要 + 在途数 |
| GET | `/api/rounds` | 轮次摘要列表（新→旧） |
| GET | `/api/rounds/{id}` | 单轮完整明细 |
| POST | `/api/rounds` | 封存当前轮（如有）并开启新一轮 |
| POST | `/api/rounds/{id}/seal` | 封存指定轮次；若为当前轮则同时开新轮（`?open_new=false` 可关闭） |
| POST | `/api/shadow-delay` | `{"delay_ms": 0..60000}` |
| GET | `/api/delist` | 当前已下架的文档编号列表 |
| POST | `/api/delist` | `{"doc_id": "..."}` 下架一篇手册，持久化后返回最新名单 |
| POST | `/api/search` | `{"query": "...", "round_id": "可选"}`，立即返回旧版结果（已按下架名单过滤） |
| GET | `/api/health` | 网关与两版搜索服务的连通性 |

`POST /api/search` 响应示例：

```json
{
  "round_id": "r1-79f905a9",
  "seq": 1,
  "legacy": { "doc_ids": ["DOC-002", "DOC-001"], "results": [], "error": null },
  "shadow": { "status": "pending", "launched": true }
}
```

向已封存轮次提交返回 `409`。

## 本地开发 / 测试

```bash
pip install -r gateway/requirements.txt fastapi 'uvicorn[standard]' httpx pytest
pytest tests -q
```

不依赖 Docker 直接跑（三个终端）：

```bash
cd services/search_service && SEARCH_RANK_VARIANT=legacy    uvicorn app.main:app --port 8101
cd services/search_service && SEARCH_RANK_VARIANT=candidate SEARCH_DELAY_MS=600 uvicorn app.main:app --port 8102
cd gateway && LEGACY_SEARCH_URL=http://127.0.0.1:8101 CANDIDATE_SEARCH_URL=http://127.0.0.1:8102 uvicorn app.main:app --port 8000
```

## 说明

- 轮次与在途计数保存在网关进程内存里，重启即清空；`uvicorn` 必须以单 worker
  运行（Dockerfile 已固定）。下架名单不在内存易失状态之列，见上文「运维手册下架」。
- 两版搜索服务共用 `services/search_service/app/data/documents.json`，
  排序算法由 `SEARCH_RANK_VARIANT` 区分，所以同一批词会稳定地出现一致 / 不一致两类结果。
  语料中含 12 篇运维手册（DOC-025～DOC-036），搜索词「手册」可命中至少 11 篇，
  便于验证下架后“排除一篇、后续结果补足十条”的行为。
