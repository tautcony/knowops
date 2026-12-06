---
name: kb-search
description: Execute scoped ripgrep full-text search over narrowed SQLite candidates via kb-cli search in strict read-only mode.
allowed-tools: Bash(kb-cli:*)
---

# kb-search: 只读作用域 Ripgrep 精确检索

通过 `kb-cli search` 先由 `index.sqlite` 缩小候选文档范围，再对磁盘上的 `doc.md` 执行精确 `rg`（ripgrep）全文匹配，返回行号、章节锚点、命中片段与 `revision`。

## 只读权限边界

- **仅允许只读命令**：`browse`、`search`、`graph`、`codegraph`、`fetch`、`expand`、`tags list`、`tags facets`、`source status`。
- **严禁**：读取 `kb/sources/archive/`，或调用任何写入命令（`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`init`、`source add`、`tags retag`、`pipeline run`）。

## 命令示例

```bash
# 关键词 / 错误码精确检索（支持中英文词、错误码、配置键）
kb-cli search "ORA-01555" --json
kb-cli search "鉴权" --category code --top-k 10 --json
kb-cli graph doc:<doc_id> --direction both --json

# 视角驱动的标签缩圈：preset 与显式 tags 取交集
# 可用预设固定为 需求分析 req / 编码 dev / 测试 test / 运维 ops（顺序即研发链路）
kb-cli search "timeout" --preset ops --tags ops:config --tag-mode all --json
kb-cli search "验收" --preset req --tags req:acceptance --json
kb-cli search "PaymentService" --preset dev --include-symbols --json
kb-cli search "回归" --preset test --json
kb-cli search "部署" --tags 运维 --exclude-tags stage:deprecated --json

# 按实体、关联文档或正则检索
kb-cli search "batch.settle" --scenario config_files --json
kb-cli search "PKG_.*SETTLE" --regex --include-needs-review --json
kb-cli search "timeout" --entity T_SETTLE_DETAIL --related-to <doc_id> --json
kb-cli search "timeout" --related-to <doc_id> --related-origin metadata --json
```

`--related-origin` 与 `graph --origin` 接受 `metadata`、`markdown`、`codegraph`、`extraction`、`metadata_entity`；`editorial` 是 `metadata` 的查询别名，响应统一报告 `metadata`。

`search --related-to` 默认只匹配未驳回的显式关系；带 `--related-type` 或 `--related-origin` 时也只匹配生效状态为 `active` 的边。需要检查驳回决定时，用 `graph --effective-state rejected` 或 `expand --include-rejected`。

## 关键规则

1. **`--revision` 透传准备**：每次检索命中均返回 `doc_id`、`revision`、`start_line`、`end_line`、`matched_lines`，后续调用 `kb-fetch` 时必须透传 `--revision <revision>`。
2. **标签组合语义**：`--tags` 默认 `all`（交集），`--tag-mode any` 为并集；标签输入会先做别名归一（如 `运维` → `role:ops`）与去重，再参与过滤；`--exclude-tags` 排除优先级最高。响应中的 `applied_tags` 是归一后的实际过滤集，可用于向用户解释命中范围。
3. **零命中放宽护栏**：
   - 若因 Agent 自行推断的过滤条件（如 `--category`、`--scenario`、`--tags`、`--preset`）导致零命中，可逐步放宽这些推断条件重查。
   - 若过滤条件是**用户显式指定**的，**严禁丢弃**，应如实报告零命中。
4. **缺口披露**：无论是否命中，均需检查响应顶层的 `degraded_sources`（`failed_count`、`unsupported_count`、`last_error`）。
5. **不可用时处理**：如遇 `INDEX_NOT_READY`、`INDEX_REBUILDING`、`INDEX_REBUILD_REQUIRED`、`GRAPH_PROJECTION_PENDING` 或 `RG_NOT_FOUND`，如实报告错误，禁止自行写入或修改工作区。
6. **图查询的参数与截断**：`kb-cli graph` 的 `--direction`（`out|in|both`）、`--effective-state`（`active|rejected|needs_review|any`）与 `--since` / `--until`（ISO 8601）取值非法时返回 `INVALID_*` 错误码（exit 1），必须如实报告，不能当作"没有关系"。默认只返回未 `deprecated` 节点的关系（诊断时可用 `--include-deprecated`）。响应的 `truncated` 为 `true` 表示结果被上限截断（边模式最多 5000 条；路径模式的返回数达到 `--budget`），应改用 `--type`、`--origin`、`--direction` 缩小范围或加大 `--budget` 后再下结论。
