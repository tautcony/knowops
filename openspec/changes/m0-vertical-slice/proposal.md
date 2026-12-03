# Proposal: Milestone 0 首版纵向切片（`m0-vertical-slice`）

## Why

当前仓库仅有 `doc/` 下的设计文档与契约定义，尚未落地可运行的 `kb-cli` 工具链。为了在 3~4 天内验证 File-First、零重型基础设施架构的可行性，需要先以 **1 个 Git 样例仓库 + 1 个本地 Markdown 目录** 端到端跑通 `sync → ingest → normalize → meta → validate → index → browse/search/codegraph/fetch/expand` 纵向切片，并满足幂等性、故障可恢复、审核与人工锁语义、中文精准检索与 Java CodeGraph、脱敏与缺证透明 5 项验收标准。

## What Changes

- 初始化 `kb_cli` Python 包骨架（`pyproject.toml` 注册 `kb-cli = kb_cli.cli:app`），提供 `kb-cli [--root <path>] [--json]` 统一入口与标准退出码（`0`/`1`/`2`/`3`）。
- 实现 `kb-cli init` 与 `kb-cli source list/add/status`，生成标准目录骨架、`kb-cli.yaml`、`.gitignore` 与 `rules/` 契约副本。
- 实现 `kb-cli sync`（M0 范围：Git 仓首次 clone / 增量 fetch+diff，本地 Markdown 目录哈希扫描）、双水位 `sources/sync-state.json` 持久化与恢复优先机制。
- 实现 `kb-cli ingest / normalize / meta / validate / index / pipeline run` 确定性治理全链路，支持纯文本白名单兜底解析（`.md`/`.txt`/`.java`/`.sql`/`.sh`/`.yaml`/`.yml`/`.json`/`.properties`/`.xml`/`.csv`/`.log`）、前置正则脱敏（`<REDACTED:TYPE>`）、`unsupported` 报告记录，以及 `merge` / `review` 人工锁与审核状态流转。
- 实现代码类多语言（Java / SQL / Shell / DB PKG\PRC）CodeGraph 符号与关系抽取（`code_symbols` / `code_edges`，含重载签名区分、静态调用、表读写 `reads_table`/`writes_table`、配置引用 `uses_config`、未解析边标注及 `commit_sha` 定位），按 `repo_id` 单事务重建。
- 实现 `kb/index/index.sqlite`（7 张表）与同代 `catalog.json` 导出，以及 `.kb-cli.lock` 读写锁并发协调与原子落盘保护。
- 实现只读查询命令 `kb-cli browse / search / codegraph / fetch / expand`（含结构化缩圈 + 定向 `rg`、`--revision` 乐观校验、`degraded_sources` 健康摘要及 `include_needs_review` 统一口径）。

## Capabilities

### New Capabilities

- `workspace-init`: 工作区目录骨架初始化、配置文件 `kb-cli.yaml` 与 `.gitignore` 生成、数据源注册表管理（`init`、`source`）。
- `source-sync`: Git 仓与本地目录增量扫描、双水位 `sync-state.json` 持久化、断点恢复与 `unsupported` 格式记录。
- `governance-pipeline`: 确定性治理流水线（`ingest`、`normalize`、`meta`、`pipeline run`）、前置脱敏、人工锁 `.proposed` 隔离与 `merge`/`review` 流转。
- `kb-validation`: `doc.meta.json` Schema、taxonomy 跨字段组合、断链、脱敏漏检与反向引用影响纯只读门禁校验（`validate`）。
- `kb-index`: `index.sqlite` 七表事务性写入与重建、`catalog.json` 同代导出、`.kb-cli.lock` 读写锁与原子落盘恢复（`index`）。
- `kb-query`: 分层缩圈与定向 `rg` 检索、带 `--revision` 校验的原文拉取、显式关系扩展与 `degraded_sources` 披露（`browse`、`search`、`fetch`、`expand`）。
- `codegraph`: 代码类多语言（Java / SQL / Shell / DB PKG\PRC）符号与调用/表读写/配置引用图谱抽取、按 `repo_id` 事务性重建与 `kb-cli codegraph` 结构化查询。

### Modified Capabilities

## Impact

- 新增 `pyproject.toml`、`kb_cli/`（`cli.py`、`core/`、`parsers/`）及单元/端到端集成测试套件。
- 复用并落地 `doc/contracts/`（`meta.schema.json`、`taxonomy.yaml`、`index_schema.sql`、`registry.example.yaml`）与 `doc/templates/` 到工作区 `rules/`。
- 外部运行依赖：Python 3.10+、`git`、`rg` (ripgrep)、Tree-sitter / SQL 解析库（如 `tree-sitter`、`tree-sitter-java`、`sqlglot`）。
