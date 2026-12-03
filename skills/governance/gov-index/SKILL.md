---
name: gov-index
description: Refresh transactional SQLite metadata and CodeGraph index, export catalog.json, or run the full governance pipeline via kb-cli index and pipeline run.
allowed-tools: Bash(kb-cli:*)
---

# gov-index: 事务性索引构建与全流程编排

在单个 SQLite 事务中更新 `kb/index/index.sqlite`（7 张契约表：`index_meta`、`docs_meta`、`doc_tags`、`doc_entities`、`doc_relations`、`code_symbols`、`code_edges`），递增 `generation_id`，并导出匹配的 `kb/index/catalog.json`（不存储 `doc.md` 全文）。

## 允许的命令

```bash
# 增量更新索引与 CodeGraph
kb-cli index --json
kb-cli index --doc <doc_id> --json

# 从 kb/docs/ 全量重建索引（新克隆工作区或索引恢复）
kb-cli index --rebuild --json

# 一键运行完整治理流水线（sync -> ingest -> normalize -> meta -> validate -> index）
kb-cli pipeline run --source <source_id> --json
kb-cli pipeline run --all [--full] --json
```

## 关键规则

1. **原子提交顺序**：写入 `.tmp` -> 标记 `committing` -> `os.replace` 更新 `doc.meta.json` 与 `doc.md` -> SQLite 事务提交 -> 导出 `catalog.json` -> 标记 `done`。
2. **CodeGraph 仓库级事务重建**：按 `repo_id` 清理并重建 `code_symbols` 与 `code_edges`，确保已删除或修改的调用目标不会残留陈旧的 `resolved` 边。
3. **只读索引重建**：`kb-cli index --rebuild --json` 在 `rebuild_state` 置为 `in_progress` 期间，只读查询将返回 `INDEX_REBUILDING`；完成后恢复 `ready`。

## 退出码与修复指引

| 退出码 | 含义 | 处理建议 |
| --- | --- | --- |
| `0` | 成功 (`ok: true`) | 检查 `data.generation_id`、`data.indexed_docs`、`data.code_symbols`、`data.code_edges`。 |
| `1` | 运行错误 (`EXIT_ERROR`) | `DOC_NOT_FOUND` 检查 `--doc`；若索引损坏或缺失，运行 `kb-cli index --rebuild --json`。 |
| `2` | 流水线校验失败 (`EXIT_VALIDATION_FAILED`) | `pipeline run` 在 `validate --strict` 阶段阻断，按 `gov-validate` 指引修复 `reports/validation-report.json` 中的违规项后重跑。 |
| `3` | 流水线存在人类锁冲突 (`EXIT_MERGE_CONFLICT`) | `pipeline run` 已完成其余文档索引，但存在 `.proposed` 待合并文档；按 `gov-meta` 指引执行 `kb-cli merge <doc_id> --diff` 并完成合并。 |
