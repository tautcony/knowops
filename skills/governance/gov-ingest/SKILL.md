---
name: gov-ingest
description: >-
  用于按分类解析待处理来源，并在写入 staging 前脱敏。用户要求 ingest 或定向解析时使用；输入须在同步状态中或由合法 doc_id / 路径指定。不用于同步、规范化、元数据治理或索引构建。
allowed-tools: Bash(kb-cli:*)
version: 1.0.0
---


# gov-ingest: 分类路由解析、入库前脱敏与 AST 提取

将 `kb/sources/sync-state.json` 中的待处理文件（或指定文档/路径）按知识分类路由解析、执行入库前敏感信息脱敏，并写入 `kb/sources/staging/<doc_id>/ingested.json`。

## 作业流程与输入

```bash
# 增量解析 pending / committing / failed 项
kb-cli ingest --changed --json

# 全量重解析
kb-cli ingest --all --json

# 定向解析指定 doc_id 或单文件
kb-cli ingest --doc <doc_id> --json
kb-cli ingest --path <file_path> --json
```

## 数据来源、校验与脱敏边界

1. **M0 纯文本白名单**：仅支持 `.md`、`.txt`、`.java`、`.sql`、`.sh`、`.yaml`、`.yml`、`.json`、`.properties`、`.xml`、`.csv`、`.log`；其余扩展名标记为 `UNSUPPORTED_FORMAT` / `unsupported`。
2. **AST 自动分发**（`category == "code"` 且 `rules/taxonomy.yaml` 中 `ast_enabled: true`）：
   - `scenario == "java"` -> `code_java`（Tree-sitter Java AST）
   - `scenario == "sql"` -> `code_sql`（sqlglot SQL 解析）
   - `scenario == "shell"` -> `code_shell`（Shell 脚本与配置/调用提取）
   - `scenario == "db_pkg_prc"` -> `code_pkg_prc`（PL/SQL Package/Procedure 解析）
3. **非代码文档**：`product_doc`、`log`、`test`、`release`、`other` 走确定性文本解析器提取标题、摘要、标签与实体。
4. **入库前强制脱敏**：所有文本在写入 `staging/` 和 `kb/docs/` 前均执行确定性脱敏，替换为 `<REDACTED:TYPE>`（如密码、Token、私钥、身份证/手机号等）。

## 输出契约与异常处理

| 退出码 | 含义 | 处理建议 |
| --- | --- | --- |
| `0` | 成功 (`ok: true`) | 检查 `data.processed`、`data.redactions` 与 `data.failed`；若 `failed` 非空，排查对应文件路径或编码后重跑 `kb-cli ingest --changed --json`。 |
| `1` | 运行/参数错误 (`EXIT_ERROR`) | `FILE_NOT_FOUND`：核对 `--path`；`UNSUPPORTED_FORMAT`：确认文件扩展名在 M0 白名单内。 |
