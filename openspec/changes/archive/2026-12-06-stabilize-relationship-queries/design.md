# Design

## Context

关系有两套投影：`doc_relations`（文档详情、`expand`、`/api/graph`、不带类型的 `search --related-to`）和 `graph_*`（`kb-cli graph`、knowledge 接口、带类型或来源的 `search`）。两套由不同函数按不同规则从同一批文件算出。图查询（`query_edges` / `query_paths`）是 CLI、Web、MCP 和 `search` 的共同入口。规格见 [proposal.md](./proposal.md)；owner 的功能决策见 `docs/review-2026-12-05/summary.md` 的"决策记录"（D-2、D-4）。

## Goals / Non-Goals

- 让图查询的三个入口对同一组参数给出同一结果，非法参数报错而不是空结果。
- 路径与边查询的结果有界、截断可见，代价随查询邻域而不是全图规模变化。
- 两套投影对目标解析、来源词汇、驳回状态给出一致答案。
- 消除升级后、首次 `index` 之前的窗口里的三个症状。
- Non-Goals：合并两套投影为一套（见 AR-001 的目标架构）；增量投影（P1-INFO-1 只测量）；关系历史与发布模型（D-1）；审阅决定的存储位置（change `share-edge-review-decisions`）。

## Decisions

- **参数校验放在查询函数入口。** `query_edges` / `query_paths` 开头调用同一个校验函数，CLI、Web、`search` 不可能行为不一致。CLI 在分流前再调用一次，使路径模式下不参与过滤的 `--since` / `--until` / 状态参数的非法值也报错。方向沿用 `search --relation-direction` 的 `INVALID_RELATION_DIRECTION`，其余为 `INVALID_EFFECTIVE_STATE`、`INVALID_REVIEW_STATE`、`INVALID_TIMESTAMP`。
- **时间参数归一化。** `updated_at` 按文本比较，所以合法 ISO 8601 时间先解析再格式化成 `utc_now_iso()` 的形式；不带时区的值按 UTC 读取。
- **budget 计返回的路径数。** BFS 出队一条完整路径才计数，达到 budget 即停止并置 `truncated=true`。停止条件无法区分"恰好没有更多路径"和"还有路径"，所以命中即报告截断，由调用方加大 budget 确认。深度是调用方声明的上界，不计入截断。当队列里已有的完整路径足够达到 budget 时不再扩展当前节点，保证工作量仍受 budget 约束。
- **边查询上限 5000，与路径 budget 的最大值一致。** 上限之后调用方用 `node_id`、`direction`、`--type`、`--origin` 缩小范围。来源过滤下推为 SQL `EXISTS`；操作者过滤仍在 Python 侧，此时需要扫描 SQL 命中的全部边。
- **证据按需加载。** 证据查询改为与边查询同条件的 JOIN，或对最终选中的边 ID 分批（每批 500）`IN`，不再出现"每条边一个 `?`"。路径查询先按起点逐层扩展（`source_node_id IN (frontier)` / `target_node_id IN (frontier)`，带谓词、方向、`effective_state='active'`），只为返回的路径加载证据 JSON。
- **目标解析共用一个函数。** `refresh_markdown_relations_in_tx` 的解析规则抽成 `resolve_markdown_relations(conn)`，返回 `(source, target, target_id)`；`project_graph_in_tx` 的 `_resolve_markdown_targets` 改为调用它。
- **来源词汇以落库值为准。** 投影里人工关系的证据来源写 `metadata`；校验与过滤处把 `editorial` 归一为 `metadata`。
- **驳回状态由 `graph_edges.effective_state` 统一判定。** `expand`、文档详情、`/api/graph` 联查 `graph_edges`，默认过滤 `effective_state='rejected'`。联查为空（投影未构建）时回退到 `doc_relations.status` 与评审决定文件，用与投影相同的状态函数计算，所以窗口里不会把全部关系过滤掉。
- **投影待构建的登记。** 迁移把图表建出来时在 `index_meta` 记 `graph_projection_state=pending`，`project_graph_in_tx` 结束时置 `ready`。没有登记但 `graph_edges` 为空而 `doc_relations` 非空的库（已被上一版代码迁移过）同样视为待构建。图查询在该状态下抛 `GRAPH_PROJECTION_PENDING`（HTTP 503）；`POST /api/knowledge/edges` 在独占锁内先跑一次增量索引补齐投影，再执行动作，三个症状用同一个机制消除。
- **原样保存。** `api_update_doc` 用 `meta.get("curated")` / `meta.get("governance")` 读取，确实要写字段时才创建块。

## Risks / Trade-offs

- 命中 budget 即 `truncated=true` 在"恰好等于 budget 条路径"时是保守的假阳性；调用方加大 budget 即可确认。
- 边查询上限 5000 没有分页参数；超过上限的全图查询只能靠过滤缩小范围。新增参数属于契约变更，留待有需要时另提。
- `expand` 等入口改读 `graph_edges` 后，依赖投影是最新的；写路径在每次关系写入后都会重投影，索引失败时投影落后于文件（P2-INFO-1 的设计说明）。
- `POST /api/knowledge/edges` 在待构建状态下会做一次全量增量索引，耗时与工作区大小相关，只在升级后的第一次写入发生。
