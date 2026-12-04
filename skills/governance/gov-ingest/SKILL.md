---
name: gov-ingest
description: Parse whitelisted plain-text files with pre-persistence redaction and CodeGraph symbol/edge extraction using kb-cli ingest.
allowed-tools: Bash(kb-cli:*)
---

# gov-ingest: 分类路由解析、入库前脱敏与 CodeGraph 提取

将 `kb/sources/sync-state.json` 中的待处理文件（或指定文档/路径）按知识分类路由解析、执行入库前敏感信息脱敏，并写入 `kb/sources/staging/<doc_id>/ingested.json`。

## 允许的命令

```bash
# 增量解析 pending / committing / failed 项
kb-cli ingest --changed --json

# 全量重解析
kb-cli ingest --all --json

# 定向解析指定 doc_id 或单文件
kb-cli ingest --doc <doc_id> --json
kb-cli ingest --path <file_path> --json
```

## 格式路由与 CodeGraph 分发规则

1. **M0 纯文本白名单**：仅支持 `.md`、`.txt`、`.java`、`.sql`、`.sh`、`.yaml`、`.yml`、`.json`、`.properties`、`.xml`、`.csv`、`.log`；其余扩展名标记为 `UNSUPPORTED_FORMAT` / `unsupported`。
2. **CodeGraph 自动分发**（`category == "code"` 且 `rules/taxonomy.yaml` 中 `codegraph_enabled: true`）：
   - `scenario == "java"` -> `code_java`（Tree-sitter Java AST）
   - `scenario == "sql"` -> `code_sql`（sqlglot SQL 解析）
   - `scenario == "shell"` -> `code_shell`（Shell 脚本与配置/调用提取）
   - `scenario == "db_pkg_prc"` -> `code_pkg_prc`（PL/SQL Package/Procedure 解析）
3. **非代码文档**：`product_doc`、`log`、`test`、`release`、`other` 走确定性文本解析器提取标题、摘要、标签与实体。
4. **入库前强制脱敏**：所有文本在写入 `staging/` 和 `kb/docs/` 前均执行确定性脱敏，替换为 `<REDACTED:TYPE>`（如密码、Token、私钥、身份证/手机号等）。

## 退出码与修复指引

| 退出码 | 含义 | 处理建议 |
| --- | --- | --- |
| `0` | 成功 (`ok: true`) | 检查 `data.processed`、`data.redactions` 与 `data.failed`；若 `failed` 非空，排查对应文件路径或编码后重跑 `kb-cli ingest --changed --json`。 |
| `1` | 运行/参数错误 (`EXIT_ERROR`) | `FILE_NOT_FOUND`：核对 `--path`；`UNSUPPORTED_FORMAT`：确认文件扩展名在 M0 白名单内。 |
