# Proposal: Phase 1 多源同步完善与 CodeGraph 深化（`phase1-codegraph-multisource`）

## Why

Milestone 0 已打通基础多语言 CodeGraph（Java/SQL/Shell/PKG\PRC）与单仓增量同步，但尚不支持发布 Tag 快照对齐、Git 重命名无损追踪、非 Git 带版本号改名归档、显式版本替换 `kb-cli update`，以及跨语言/跨仓调用链解析（如 Shell → SQL/PKG、Java DAO → 存储过程）与大规模仓库增量依赖图失效。Phase 1 补齐这些生产级多源同步与 CodeGraph 深化能力。

## What Changes

- 扩展 `kb-cli sync`：支持 `--ref <tag|sha>` 只读快照同步（不改写默认分支水位）、`--full` 全量重扫、Git `R`（重命名）无缝更新 `source.git.file_path` 与 `source_key`。
- 对齐新版可扩展契约：更新 `rules/` 与 `kb_cli/resources/contracts/`（`meta.schema.json` 动态 `taxonomy_code`、`taxonomy.yaml` 多格式 `parsers` 路由、`index_schema.sql` `docs_meta.llm_processing_state` 迁移与回填），支持 `ingest [--type <category/scenario>]` 与 `pipeline_version` 规则升级重算。
- 实现非 Git 文档身份锚定与冲突策略：按 `taxonomy.yaml` 的 `source_key_normalize_patterns` 剥离版本/日期后缀并按 `source_key_conflict_policy`（默认 `error`）检测同目录冲突。
- 实现 `kb-cli update <doc_id> --file <new_file> [--force]` 显式替换与迁移绑定，旧原件自动归档至 `sources/archive/<doc_id>/`。
- 深化 CodeGraph：实现跨语言/跨仓符号解析（Shell → Java/SQL/PKG、Java → SQL/PKG）以及按依赖图增量失效重建，替换大规模仓库全仓重算。

## Capabilities

### New Capabilities

- `multisource-sync-advanced`: Git `--ref` 快照同步、`--full` 重扫、重命名 `R` 追踪、非 Git 文件名版本后缀归一与冲突策略、以及 `kb-cli update` 显式替换归档。
- `codegraph-cross-lang-deepening`: 跨语言/跨仓调用链与表/存储过程引用解析，以及大规模仓库增量依赖图失效重建。

### Modified Capabilities

## Impact

- 扩展 `kb_cli/core/sync.py`、`kb_cli/core/update.py`、`kb_cli/core/codegraph.py` 与 `kb_cli/parsers/code_*.py`。
