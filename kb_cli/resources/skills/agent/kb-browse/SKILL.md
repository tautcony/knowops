---
name: kb-browse
description: Browse knowledge base metadata and tags in read-only mode via kb-cli browse to narrow candidate documents before searching or fetching.
allowed-tools: Bash(kb-cli:*)
---

# kb-browse: 只读元数据目录路由

通过 `kb-cli browse` 查询 `index.sqlite` 中的文档元数据与标签目录，在全文检索前先确定候选文档范围与分类分布。

## 只读权限边界

- **仅允许只读命令**：`browse`、`search`、`graph`、`codegraph`、`fetch`、`expand`、`tags list`、`tags facets`、`source status`。
- **严禁**：读取 `kb/sources/archive/`，或调用任何写入命令（`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`init`、`source add`、`tags retag`、`pipeline run`）。

## 命令示例

```bash
# 按分类、标签、状态浏览文档目录（标签支持别名，运维 → role:ops）
kb-cli browse --category code --tags role:ops --status published --json

# 视角预设：需求分析 → 编码 → 测试 → 运维（--preset 的排除项自动生效）
kb-cli browse --preset req --tags req:interface_contract --tag-mode all --json
kb-cli browse --preset dev --json
kb-cli browse --preset test --json
kb-cli browse --preset ops --json

# 排除废弃内容并附带命中代码符号
kb-cli browse --tags role:ops --exclude-tags stage:deprecated --include-symbols --json

# 先看标签分布，再决定缩圈维度
kb-cli tags facets --preset ops --json
kb-cli tags list --json

# 按场景、负责人或包含/排除待审核文档浏览
kb-cli browse --category product_doc --scenario batch_api --include-needs-review --json
kb-cli browse --owner team-settle --exclude-needs-review --json
```

## 输出要点与约束

1. **返回字段**：`data.total`、`data.include_needs_review`、`data.tag_mode`、`data.applied_tags`、`data.excluded_tags`、`data.docs[]`（含 `doc_id`、`title`、`category`、`scenario`、`summary`、`tag_type`、`tags`、`status`、`update_state`、`revision`、`owner`、`updated_at`）；带 `--include-symbols` 时另有 `data.symbols[]`。
2. **标签语义**：`--tags` 默认按 `all`（同时满足）取交集，`--tag-mode any` 为并集；`--preset` 展开的标签始终与显式 `--tags` 取交集，`--exclude-tags` 优先级最高。
3. **禁止凭摘要作答**：`browse` 返回的 `summary` 仅用于定位候选 `doc_id`，不可直接作为结论依据；必须后续使用 `kb-fetch --revision <N>` 读取正文验证。
4. **`needs_review` 与 `degraded_sources`**：关注 `update_state == "needs_review"` 标记与响应顶层 `degraded_sources` 列表。
5. **错误处理**：若返回 `INDEX_NOT_READY` 或 `INDEX_REBUILDING`，暂停检索并提示联系治理管理员重建索引，不得自行调用 `kb-cli index`；`UNKNOWN_TAG_PRESET` 表示预设名不存在，用 `tags list` 核对可用预设。
