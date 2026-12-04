---
name: kb-browse
description: Browse knowledge base metadata and tags in read-only mode via kb-cli browse to narrow candidate documents before searching or fetching.
allowed-tools: Bash(kb-cli:*)
---

# kb-browse: 只读元数据目录路由

通过 `kb-cli browse` 查询 `index.sqlite` 中的文档元数据与标签目录，在全文检索前先确定候选文档范围与分类分布。

## 只读权限边界

- **仅允许只读命令**：`browse`、`search`、`codegraph`、`fetch`、`expand`、`source status`。
- **严禁**：读取 `kb/sources/archive/`，或调用任何写入命令（`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`init`、`source add`、`pipeline run`）。

## 命令示例

```bash
# 按分类、标签、状态浏览文档目录
kb-cli browse --category code --tags auth --status published --json

# 按场景、负责人或包含/排除待审核文档浏览
kb-cli browse --category product_doc --scenario batch_api --include-needs-review --json
kb-cli browse --owner team-settle --exclude-needs-review --json
```

## 输出要点与约束

1. **返回字段**：`data.total`、`data.include_needs_review`、`data.docs[]`（含 `doc_id`、`title`、`category`、`scenario`、`summary`、`status`、`update_state`、`revision`、`owner`、`updated_at`）。
2. **禁止凭摘要作答**：`browse` 返回的 `summary` 仅用于定位候选 `doc_id`，不可直接作为结论依据；必须后续使用 `kb-fetch --revision <N>` 读取正文验证。
3. **`needs_review` 与 `degraded_sources`**：关注 `update_state == "needs_review"` 标记与响应顶层 `degraded_sources` 列表。
4. **错误处理**：若返回 `INDEX_NOT_READY` 或 `INDEX_REBUILDING`，暂停检索并提示联系治理管理员重建索引，不得自行调用 `kb-cli index`。
