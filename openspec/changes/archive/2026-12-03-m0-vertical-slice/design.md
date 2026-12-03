# Design: Milestone 0 首版纵向切片（`m0-vertical-slice`）

## Context

本仓库目前仅包含方案设计文档（`doc/00`~`05`）、冻结契约（`doc/contracts/`）与标准排版模板（`doc/templates/`），尚无实现代码。Milestone 0 的目标是建立统一 Python CLI 包 `kb_cli`（命令入口 `kb-cli`），以“1 个 Git 样例仓库 + 1 个本地 Markdown 目录”跑通全链路纵向切片，验证 File-First、SQLite 结构化缩圈 + 定向 `rg`、多语言 CodeGraph（Java/SQL/Shell/PKG\PRC）、人工锁与脱敏/容错机制。

## Goals / Non-Goals

**Goals:**
- 构建 `kb_cli` 模块化架构：`cli.py`（命令路由与 `--json` 统一封装）、`core/`（工作区配置、文件锁、Git/本地同步、双水位恢复、脱敏、规整、元数据、校验、SQLite/catalog 索引、rg 检索、CodeGraph）、`parsers/`（纯文本白名单兜底 + Java/SQL/Shell/PKG\PRC CodeGraph 解析）。
- 严格落地 `doc/contracts/meta.schema.json`、`taxonomy.yaml`、`index_schema.sql` 与 `templates/`。
- 通过 5 项 M0 验收标准（幂等稳定、故障可恢复、审核与锁语义、中文/错误码检索与 CodeGraph、`degraded_sources` 与脱敏边界）。

**Non-Goals:**
- 不包含跨仓库/跨语言深度链接解析与增量依赖图失效（归入 `phase1-codegraph-multisource`）。
- 不包含 Word/PDF/Excel/OpenAPI/图表等富文档解析器及 `--with-llm` 增强（归入 `phase2-rich-parsers`）。
- 不包含 `skills/governance/` 与 `skills/agent/` Markdown 编排层（归入 `phase3-skills`）。
- 不包含 `kb-cli web` FastAPI 与 SPA 前端（归入 `phase4-web-ui`）。

## Decisions

1. **CLI 框架与包结构**：使用 `Typer`（或 `Click`）构建 `kb_cli/cli.py`，`pyproject.toml` 注册 `kb-cli = kb_cli.cli:app`。所有业务能力下沉到 `kb_cli/core/`，确保后续 `kb-cli web` 可直接复用而无重复逻辑。
2. **工作区文件锁（`.kb-cli.lock`）**：采用 `fcntl.flock`（POSIX `LOCK_EX` / `LOCK_SH`）协调并发。写命令（`sync/ingest/normalize/meta/index/pipeline/merge/review`）持 `LOCK_EX`；只读命令（`browse/search/codegraph/fetch/expand`）持 `LOCK_SH`，`fetch` 在同一读锁内校验 `revision` 并读取磁盘文件。
3. **原子落盘与断点恢复**：
   - `sync-state.json` 记录 `fetched_commit_sha`、`processed_commit_sha` 与每条任务状态（`pending` / `committing` / `done` / `failed` / `unsupported`）。
   - 写盘顺序：`doc.meta.json.tmp` + `doc.md.tmp` → `sync-state.json` 置 `committing` → `os.replace(doc.meta.json)` → `os.replace(doc.md)` → SQLite 单事务更新并递增 `index_meta.generation_id` → 导出 `catalog.json` → 置 `done`。
   - 禁止在 WAL 活跃连接下热 `rename` 覆盖 `index.sqlite`。
4. **多语言 CodeGraph 实现**：
   - `code_java.py`：使用 `tree-sitter` + `tree-sitter-java` 提取类/接口/方法定义（`symbol_id` 含参数类型签名防重载冲突）、调用/继承/实现/导入边及 `@Value`/`System.getenv`/`getProperty` 配置引用。
   - `code_sql.py` & `code_pkg_prc.py`：使用 `sqlglot` 结合过程块边界解析提取 `package`/`procedure`/`function`/`table` 符号与 `reads_table`/`writes_table`/`calls` 边。
   - `code_shell.py`：提取 Shell 函数/脚本符号、脚本/命令调用及 `$VAR`/`${VAR}` `uses_config` 边。
   - `kb-cli index` 按 `repo_id` 在单事务内全量清理并重建该仓符号与边。
5. **纯文本白名单与前置脱敏**：M0 仅解析 `.md`/`.txt`/`.java`/`.sql`/`.sh`/`.yaml`/`.yml`/`.json`/`.properties`/`.xml`/`.csv`/`.log`，其余格式记录到 `reports/sync-report.json` 的 `unsupported`；`log` 与 `config_files`/`env_vars` 在 `ingest` 阶段即执行正则脱敏（`<REDACTED:TYPE>`）。

## Risks / Trade-offs

- **Tree-sitter 环境依赖**：`tree-sitter-java` 需要预编译 wheel 或 C 编译器；在 `pyproject.toml` 中固定兼容版本并提供清晰报错信息。
- **跨文件静态解析精度**：M0 仅做单仓内静态名称/导入匹配，无法解析的动态反射或外部库调用显式标为 `resolution_status: unresolved`，不误导调用方。
- **外部工具 `rg` 与 `git`**：运行时检查 `git` 与 `rg` 可用性，缺失时在 `--json` 中返回明确错误码并退出 `1`。
