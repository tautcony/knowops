---
name: gov-meta
description: Deterministically extract/refresh doc.meta.json (preserving curated fields), resolve human-lock .proposed conflicts via merge, and manage review states.
allowed-tools: Bash(kb-cli:*)
---

# gov-meta: 元数据提取、人类锁隔离与审阅合并

确定性提取与刷新 `doc.meta.json`（含 `sections` 行号锚点、`content_hash`、`source`、`governance`），同时严格保护人工 `curated` 字段与人类编辑锁。

## 允许的命令

```bash
# 1. 提取/刷新元数据
kb-cli meta --changed --json
kb-cli meta --all --json
kb-cli meta --doc <doc_id> --json

# 2. 解决人类锁 .proposed 冲突
kb-cli merge <doc_id> --diff --json
kb-cli merge <doc_id> --accept-proposed --json
kb-cli merge <doc_id> --keep-human --json

# 3. 更新文档审阅状态、负责人、curated 批注或人类锁
kb-cli review <doc_id> [--status draft|reviewed|published|deprecated] [--note "<text>"] [--owner <owner>] [--lock | --unlock] --json
```

## 关键规则

1. **纯确定性提取**：`kb-cli meta` 不调用 LLM；若需知识提炼，引导至 `kb-cli extract submit` 或 `kb-cli pipeline run --with-llm`（当增强层启用时）。
2. **`curated` 永不覆盖**：刷新机器生成的 `sections`、`summary`、`tags`、`entities` 时，必须完整保留既有的 `curated`（如 `curated.notes`、`curated.extra_tags`）。
3. **人类锁隔离（`lock_human_edits: true`）**：上游变更不会覆盖 `doc.md`/`doc.meta.json`，而是生成 `doc.md.proposed` 与 `doc.meta.proposed.json` 并递增 `governance.revision`。
4. **未加锁已发布文档变更**：当 `lock_human_edits: false` 且 `status == "published"` 的文档发生实质内容更新时，`governance.update_state` 自动置为 `needs_review`。

## 退出码与修复指引

| 退出码 | 含义 | 处理建议 |
| --- | --- | --- |
| `0` | 成功 (`ok: true`) | 检查 `data.updated` 与 `data.proposed`。若 `proposed` 非空，提示人工执行 `merge`。 |
| `1` | 运行/参数错误 (`EXIT_ERROR`) | `DOC_NOT_FOUND`：核对 `doc_id`；`INVALID_ARGUMENTS`：不可同时传 `--lock` 与 `--unlock`。 |
| `3` | 人类锁合并冲突 (`EXIT_MERGE_CONFLICT` / `HUMAN_LOCK_CONFLICT`) | 先运行 `kb-cli merge <doc_id> --diff --json` 查看差异，再按审阅结论执行 `--accept-proposed`（采纳上游）或 `--keep-human`（保留人工版本并记录忽略哈希）。 |
