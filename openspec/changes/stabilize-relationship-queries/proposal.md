# Proposal

## Why

提交 `b3aee8f` 的审查（`docs/review-2026-12-05/`）发现：关系查询的参数写错时会以"0 条结果"结束，路径查询的 budget 会丢弃已经发现的路径，边数超过 SQLite 单条语句的变量上限时直接报错；两套关系投影（`doc_relations` 与 `graph_*`）对同一条关系给出不同的目标解析、来源名称和驳回状态；升级后、首次索引之前的窗口里关系管理不可用。Agent 会把"参数写错"和"被驳回"都当成"没有关系"。

## What Changes

- **BREAKING** `graph`、`GET /api/knowledge/edges`、`GET /api/knowledge/paths` 与 MCP 的 `kb_graph` 对非法的 `direction`、`effective_state`、`review_state` 和非 ISO 8601 的 `since` / `until` 返回错误码，不再返回 0 条。
- **BREAKING** 路径查询的 `budget` 改为"返回的路径数上限"；命中 budget 时 `truncated` 为 `true`。边查询最多返回 5000 条，超出时 `truncated` 为 `true`。
- **BREAKING** 已驳回的关系在所有只读入口默认不出现（`expand`、文档详情、`/api/graph`、`search --related-to`、`graph`）；`expand --include-rejected`、文档详情的 `include_rejected` 与"显示已驳回"开关提供显式查看方式。
- 两套投影共用同一个目标解析规则：链接目标被废弃、删除或歧义时，两边都不再报告这条关系。
- 关系的来源统一报告为 `metadata`，`editorial` 保留为查询别名。
- 索引迁移后、首次 `index` 之前：图查询返回 `GRAPH_PROJECTION_PENDING` 并提示运行 `kb-cli index`；文档详情照常报告关系状态；关系写入先补齐投影。
- `PUT /api/docs/{doc_id}` 原样保存返回 `changed: false`，不再写入空的 `curated` / `governance` 块。
- 兼容路由 `POST /api/docs/{id}/relations` 删除被忽略的 `status` 字段（owner 已确认只有 Web 界面在用）。

## Capabilities

### New Capabilities

（无）

### Modified Capabilities

- `kb-query`：图查询参数校验、有界查询的截断披露、只读入口之间的关系一致性、来源词汇、驳回的可见性。
- `kb-index`：迁移后待构建的图投影状态的登记、披露与清除。
- `web-management-ui`：文档详情与图谱页对已驳回关系的显示、原样保存的无变化判定、兼容路由的请求体。

## Impact

涉及 `kb_cli/core/search/knowledge_graph.py`、`markdown_links.py`、`query.py`、`kb_cli/core/db.py`、`kb_cli/cli.py`、`kb_cli/web/docs_api.py`、`graph_api.py`、`app.py`、`web/src/views/{DocDetailView,GraphView}.vue`，以及 `doc/04` 与 `kb-search` / `kb-expand` 技能文档。审阅决定的存储位置迁移（P1-P2-6）单独由 change `share-edge-review-decisions` 提出。
