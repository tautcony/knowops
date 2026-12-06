# Tasks

任务按审查 finding 分组，编号与 `docs/review-2026-12-05/fix-checklist.md` 一致。

## 1. 查询层

- [x] 1.1 (P2-P2-2) 图查询共用参数校验：枚举与 ISO 8601 时间的错误码、时间归一化、CLI 路径模式下的提前校验；回归测试覆盖 CLI、Web、MCP；`doc/04` 写明合法取值。
- [x] 1.2 (P1-P2-2) 路径查询的 budget 改为返回路径数，命中即 `truncated=true`；hub 节点的 1 跳查询返回全部直接边。
- [x] 1.3 (P1-P2-3) 证据查询改为 JOIN 或分批，`query_edges` 加 5000 上限与 `truncated`，`query_paths` 只加载查询邻域；记录代表性工作区的路径查询耗时。
- [x] 1.4 (P1-P2-3) `_source_document_revisions` 的 `IN` 列表分批。

## 2. 两套关系投影的一致性

- [x] 2.1 (P1-P2-1) 两处共用同一个链接目标解析规则；回归测试覆盖目标被废弃、被删除、恢复、歧义。
- [x] 2.2 (P1-P2-5) 来源统一报告为 `metadata`，`editorial` 作为查询别名；help、`doc/04`、技能文档写明合法取值。回归覆盖新旧投影（含 CLI、search、Web 及文档详情），`uv run pytest -q` 203 passed，MCP parity test 通过，`npm --prefix web run build` 通过。
- [x] 2.3 (P2-P2-3) 迁移登记 `graph_projection_state`；图查询在待构建时报 `GRAPH_PROJECTION_PENDING`；文档详情回退；关系写入先补齐投影；README 升级说明。旧 d12522a 工作区复现确认迁移窗口和恢复流程；回归覆盖 CLI/Web/MCP、稳定边 ID、审阅覆盖及 ready 空图；`uv run pytest -q` 206 passed。

## 3. 写路径

- [x] 3.1 (P2-P2-4) `PUT /api/docs/{doc_id}` 原样保存返回 `changed: false`，不写入空的 `curated` / `governance` 块；正文与元数据字节、revision、索引代际保持不变。覆盖 metadata-only、status-only 和 curated 写入；`uv run pytest -q` 207 passed。

## 4. 驳回的可见性

- [x] 4.1 (P1-P2-4) `expand --include-rejected`（CLI 与 MCP）、文档详情 `include_rejected`、`/api/graph` 与 `search --related-to` 默认不返回已驳回关系。
- [x] 4.2 (P1-P2-4) 文档详情页"显示已驳回"开关；图谱画布与证据面板不显示已驳回关系。
- [x] 4.3 (P1-P2-4) 跨入口一致性测试：同一节点的 confirmed、rejected、body-link 集合在 `expand`、`GET /api/docs/{id}`、`/api/graph`、`kb-cli graph` 之间一致；覆盖拒绝的 `declares` 与聚合 CodeGraph imports；`uv run pytest -q` 209 passed。
- [x] 4.4 (P1-P2-4) `doc/04` 与 `kb-expand`、`kb-search` 技能文档说明驳回的可见性；`npm --prefix web run build` 通过。

## 5. 前端与契约收尾

- [x] 5.1 (P3-P2-1) 来源列表页码随 `filteredSources.length` 收敛到有效范围；保留筛选和页长重置。`npm --prefix web run build` 通过；浏览器验证 25→19 刷新后显示 19 行、第 1 页、无空态；筛选与页长路径通过。截图 `reports/kb-cli-review-ui.uuESUi/sources-refresh-19.png`。
- [x] 5.2 (P3-P2-2) 图谱证据区有 idle/loading/ready/error 状态；当前请求错误显示实际原因，generation + selected ID 校验阻止过期成功/失败结果覆盖状态。浏览器 503、延迟 A→B、mutation 后 500 均通过；Vite build 通过。截图 `reports/kb-cli-review-ui.uuESUi/graph-evidence-503.png`。
- [x] 5.3 (P2-INFO-2) 删除 `DocRelationRequest.status`，同步 `doc/04`；OpenAPI 回归确认字段不存在且 `expected_revision` 仍为必填，目标测试通过。
