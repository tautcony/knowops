# AGENTS.md

面向在本仓库内改代码的 AI Agent（以及新加入的人类开发者）。
`README.md` 讲「怎么用」，本文件讲「怎么改、不能碰什么、怎么验证」。

---

## 1. 事实基线

- Python 包名 `kb-cli`，入口 `kb_cli.cli:app`（Typer），版本 `kb_cli/__init__.py:__version__`。
- 技术栈：Typer / FastAPI / sqlite3（裸 SQL，无 ORM）/ tree-sitter + sqlglot / Vue 3 + Vite + Naive UI + Monaco。
- 已建 `.venv` + `uv.lock`。**统一用 `uv run ...`**，不要直接 `python`，避免解释器与依赖错位。
- CI 在 `.github/workflows/ci.yml`：pytest（3.12）+ 前端 `npm run build`（含 `vue-tsc`）+ wheel 打包校验。
  本地没有 ruff/mypy 配置，**提交前仍必须自己跑 pytest**（CI 只做兜底）。
- 工作区锁在 macOS / Linux 使用 `fcntl.flock`，在 Windows 使用 `LockFileEx`（`kb_cli/core/lock.py`）。发布平台见 `.github/workflows/ci.yml` 的单文件构建矩阵。
- 本仓库自身也被当作 kb-cli 工作区使用：根目录存在 `kb/`、`.kb-cli/`、`kb-cli.yaml`，它们都已被 `.gitignore` 忽略。

---

## 2. 常用命令

```bash
# 依赖与测试
uv sync --extra dev
uv run pytest -q
uv run pytest tests/test_web_*.py -q             # 只跑 Web 相关
uv run pytest -q -k "ast"                  # 按名称过滤

# CLI
uv run kb-cli --help
uv run kb-cli --root /tmp/ws browse --json

# 前端（改 web/src 时）
npm --prefix web ci
npm --prefix web run dev -- --open               # 需另开终端：uv run kb-cli web --port 8765
npm --prefix web run build                       # = vue-tsc 类型检查 + vite build 到 kb_cli/web/static

# 打包（会重新执行 npm ci + vite build，需要 npm）
uv build
```

注意：`setup.py` 的 `BuildPy` 在 `editable_mode` 下直接 return，**可编辑安装不会产出前端静态资源**。
此时 `kb-cli web` 只有 API，页面要走 Vite dev server；不要为了「页面 404」去手工拷 `dist/`。

---

## 3. 代码地图

| 路径 | 职责 | 改动注意 |
|---|---|---|
| `kb_cli/cli.py` | 所有命令定义、`CLIContext`、`_run_command` 输出封装 | 新命令必须走 `_run_command` 或显式 `emit_response`，不要 `print` |
| `kb_cli/core/envelope.py` | `KBError`、退出码、JSON 信封 | 改输出协议先改这里，再同步 `doc/04` 与技能示例 |
| `kb_cli/core/config.py` | `init` 骨架、`kb-cli.yaml` 默认值、契约加载 | `load_meta_schema` / `load_index_schema_sql` **永远读打包资源** |
| `kb_cli/core/db.py` | `index.sqlite` 打开、快速迁移、`ensure_column` | 加列必须写成可重入迁移（`migrate_index_db_in_tx`） |
| `kb_cli/core/lock.py` | `.kb-cli.lock` 的 `LOCK_SH` / `LOCK_EX` | 任何写盘都要进独占锁；查询进共享锁 |
| `kb_cli/core/doc_utils.py` | `doc_id`、路径解析、哈希、解析器名解析、`utc_now_iso` | 时间统一 UTC ISO，别用 `datetime.now()` |
| `kb_cli/core/tags.py` | 命名空间标签校验/归一化、视角预设、分面统计、`retag_docs` | 标签修改需同步 `taxonomy.yaml` 契约 |
| `kb_cli/core/redact.py` | 确定性脱敏 | 脱敏必须在落盘/送模型之前 |
| `kb_cli/core/pipeline/` | 治理各阶段：`sync` `ingest` `normalize` `meta` `validate` `update` `merge_review` `sources` | `runner.py` 是唯一编排入口 |
| `kb_cli/core/search/` | `index.py`（建索引）、`query.py`（browse/search/fetch/expand）、`ast.py` | 索引不存正文，检索落盘读原文 |
| `kb_cli/core/extraction/` | 任务队列、worker、ACP/Pi 适配器、结果校验、状态计算 | 队列语义改动要同步 `doc/06` |
| `kb_cli/parsers/` | `BaseParser` + 注册表 + 各语言/文档解析器 | 注册集中在 `parsers/__init__.py` |
| `kb_cli/web/app.py` | FastAPI 工厂、`KBError → HTTP` 映射、SPA fallback | 新 router 在这里挂载 |
| `kb_cli/web/docs_api.py` / `extraction_api.py` / `config_api.py` | HTTP 接口薄层，复用 `core` | 不要在 Web 层重写业务逻辑 |
| `web/src/` | Vue 页面、`api/client.ts`、Monaco 封装 | 页面标题在 `router/index.ts`，导航在 `App.vue` |
| `skills/` | `governance/` 保存治理技能，`agent/` 链接到随包发布的查询技能 | 工作区可在 `extraction/` 添加自定义提炼技能 |
| `kb_cli/resources/` | 随包发布的 contracts / templates / skills | `init` 与 `skills update` 从这里复制，是发行真源 |
| `doc/` | 方案设计文档 `00`–`06` + `contracts/` | 契约/协议改动要同步 |
| `openspec/` | 变更提案（`changes/`）与能力规格（`specs/`） | 较大改动先 proposal |

---

## 4. 数据流与不变量

1. **流水线顺序固定**：`sync → ingest → normalize(staging) → meta(validate) → index`。
   `ingest/normalize/meta` 先写 staging，`meta` 校验通过后才落 `kb/docs/`，最后统一刷新索引。
   中途失败会抛 `KBError`，并把 `last_error` 回写到 `sync-state.json`。
   例外：分块并行路径（`chunk_size` 小于待处理数或有在线 Worker）按块各自校验、各自提交，
   **没有跨块全局原子性**；单块内部仍然遵守「校验通过才落盘」。
2. **索引是派生数据**：`kb/index/` 随时可由 `kb/docs/` 重建（`index --rebuild`）。
   不要把它当状态真源，也不要手写 SQL 修补；改结构走迁移或 `--rebuild`。
3. **四份持久状态别混**：
   - `kb/index/index.sqlite`：派生查询索引，可由 `kb/docs/`、AST 数据与 `kb/edge-reviews.json` 重建；含 `generation_id` + `rebuild_state`，不可当作关系历史真源。
   - `.kb-cli/jobs.sqlite`：提炼任务，**不可丢**；快照与候选在 `.kb-cli/extract/<job_id>/`。
   - `kb/sources/sync-state.json`：同步水位与待处理/失败项。
   - `kb/edge-reviews.json`：关系的人工审阅/驳回决定，**入 Git、不可丢、不可由 `kb/docs` 重建**。旧版 `.kb-cli/edge-reviews.json` 在首次索引或写入时迁移；canonical 文件损坏时写入口拒绝写入，备份在 `.kb-cli/edge-reviews.corrupt.json`。
     读写只能经 `kb_cli/core/search/knowledge_graph.py` 的 `read_edge_reviews` / `load_edge_reviews`：
     文件损坏时写入口拒绝写入（`EDGE_REVIEWS_CORRUPT`），索引按「没有决定」继续并在 `warnings` 告警。Token Web 模式的审阅者是共享身份 `workspace_shared_principal`，不能归因到具体用户。
4. **机器不改人工**：`curated` 区与 `lock_human_edits` 是硬约束；人工锁开启时机器只写
   `doc.md.proposed` / `doc.meta.proposed.json`，绝不直接覆盖正文。
5. **错误必须是 `KBError(code=..., exit_code=...)`**：`code` 供 Agent 分支判断（如
   `INDEX_NOT_READY`、`REVISION_MISMATCH`、`AST_NOT_READY`），不要用裸 `Exception`
   或随意字符串。CLI 层负责把它转成信封与退出码。
6. **只读查询必须带 `degraded_sources`**：让调用方能区分「没有匹配」和「数据源坏了」。
7. **写接口必须校验 `expected_revision`**：CLI 的 `fetch --revision`、Web 的
   `PUT /api/docs/{id}` 与 `POST /api/docs/{id}/merge` 都依赖乐观锁；新增写路径不要漏。

---

## 5. 常见改动配方

### 5.1 新增 / 修改 CLI 命令

1. 在 `kb_cli/core/` 实现可复用函数，返回 `(data: dict, human_text: str)`。
2. 在 `cli.py` 定义 Typer 命令，调用 `_run_command(command_name=..., json_mode=..., fn=...)`。
3. 同步更新 `doc/04_kb-cli命令行与Web管理端设计.md` 的命令树，以及 `skills/governance/` 和
   `kb_cli/resources/skills/` 中引用该命令的示例。
4. 补测试：优先 `tests/test_sync_and_governance.py` / `test_extraction_pipeline.py` / `test_init_and_sources.py` 的风格，
   用 `typer.testing.CliRunner` 断言 `--json` 信封。

### 5.2 新增解析器

1. 在 `kb_cli/parsers/` 下实现 `BaseParser.parse(raw_path, context) -> list[ParsedUnit]`；
   文本类可直接用 `TextFunctionParserAdapter` 包一个 `parse_*` 函数。
2. 在 `kb_cli/parsers/__init__.py:ensure_builtin_parsers_registered()` 注册，名字要与
   `taxonomy.yaml` 的 `parser:` 字段一致。
3. 在 `taxonomy.yaml` 的 `scenarios.<scenario>.parsers[].formats` 增加扩展名路由。
4. 若要抽 AST，填充 `ParsedUnit.symbols` / `edges`，并确保 `ast_enabled: true`。
5. 解析器内部**不要自己脱敏**（适配器/入库层已做），但也不要把未脱敏内容写进 `extra`。

### 5.3 改 `meta.schema.json` / 索引结构

- 元数据 schema：改 `kb_cli/resources/contracts/meta.schema.json`（运行时只读这一份）。
- 索引：先改 `kb_cli/resources/contracts/index_schema.sql`，同时给 `core/db.py` 加可重入迁移。
  **新增表/索引**不会被已有库的快速迁移覆盖，需要在变更说明里要求 `kb-cli index --rebuild`。
- 仓库里还有 `rules/`、`doc/contracts/` 两份同名副本，用于本仓库工作区与设计文档。
  改契约时三处一起改，或在 PR 说明里明确「以打包副本为准、其余待同步」。
- 版本号：`schema_version` 目前为 `1.1`，破坏性变更需评估 `doc_utils.compute_pipeline_version`。

### 5.4 新增 Web 接口 / 页面

- 后端：在 `kb_cli/web/*_api.py` 的 `APIRouter` 上加路由（前缀 `/api`），
  抛 `KBError` 即可，`app.py` 的 `exception_handler` 会映射 400/404/409。
- 写操作：进 `workspace_lock(ws, exclusive=True)`，返回 `config_revision` / `revision` 供前端做乐观锁。
- 前端：`web/src/api/client.ts` 加请求 → `views/*.vue` 建页面 → `router/index.ts` 注册并补 `pageTitles`。
  Markdown 渲染必须过 `DOMPurify`，Mermaid 保持 `securityLevel: 'strict'`。
- 验证：`npm --prefix web run build`（含 `vue-tsc` 类型检查）+ `tests/test_web_*.py`。

### 5.5 技能与 AGENTS 区块

- `kb_cli/resources/skills/agent/*` 和 `kb_cli/resources/skills/extraction/*` 分别是内置查询和提炼技能的唯一维护位置。
  `skills/agent/` 是查询技能的路径链接。内置提炼技能的 `verify_candidate.py` 随技能进入任务快照。
- `kb-cli init` / `kb-cli skills update` 会把 agent 技能释放到 `.agents/skills/`，并维护
  目标工作区 `AGENTS.md` 里的 `<!-- KB-CLI:START -->` / `<!-- KB-CLI:END -->` 区块。
  这段生成逻辑在 `core/skills_release.py`，改文案要改那里，不要手改生成结果。
- 提炼技能解析优先级：`<ws>/skills/extraction/`（工作区覆盖）→ 打包内建 → `.agents/skills` / `.claude/skills`。
- 新增技能必须带 YAML frontmatter（`name`、`description`），并让 `tests/test_skills_validation.py` 通过。

---

## 6. 编码约定

- Python 3.10+ 语法；模块首行 `from __future__ import annotations`；类型注解齐全。
- 数据结构用 `dataclass`；路径一律 `pathlib.Path`；不要新增全局可变状态。
- 时间统一 `kb_cli.core.doc_utils.utc_now_iso()`。
- docstring 用英文，代码注释英文；面向用户的中文只出现在 `doc/`、`README`、Web UI 与部分技能说明。
- 依赖要克制：新增依赖必须同时落到 `pyproject.toml` 与 `uv.lock`（`uv lock`），并说明为什么
  标准库/SQLite 不够用。不要引入 ORM、任务框架或向量库作为「顺手」升级。
- CLI 人类可读输出保持英文短句（与现有命令一致）；JSON 字段名一经发布即视为契约，不要重命名。
- 不提交生成物：`build/`、`dist/`、`kb_cli/web/static/`、`*.egg-info/`、`.DS_Store`、`kb/`、`.kb-cli/`。

---

## 7. 测试策略

- 全部测试在 `tests/`，覆盖：端到端主链路（`test_e2e_pipeline.py`）、初始化与数据源、
  同步与治理、校验/索引/AST、富文档解析、Web UI 与提炼队列、技能结构校验、排障评测。
- 大多数用例是**端到端**的：用 `tmp_path` 建临时工作区、造本地 git 仓库、跑真实 SQLite 与文件系统。
  新增测试请沿用这个模式，**不要把仓库根目录的 `kb/` 当测试夹具**。
- 需要 git 的用例会 `git init` 临时仓库；若在无 git 的环境跑，相关用例会失败，这是预期。
- 前端没有单元测试，靠 `vue-tsc` 与手工验证；改 UI 时至少跑一次 `npm --prefix web run build`。

提交前清单：

```bash
uv run pytest -q
uv run kb-cli --help > /dev/null          # 确认命令注册没坏
npm --prefix web run build                # 仅在改了 web/ 时
```

---

## 8. 变更流程

- 提交信息沿用现有风格：`feat(web): ...`、`fix: ...`、`refactor: ...`、`docs(openspec): ...`、
  `chore: ...`。一个提交做一件事。
- 涉及协议/契约/队列语义的改动，先走 OpenSpec：`.agents/skills/openspec-*` 下有完整工作流，
  提案放 `openspec/changes/<change-id>/`，能力规格在 `openspec/specs/`，完成后归档到
  `openspec/changes/archive/`。不要直接改 `openspec/specs/` 绕过提案。
- 不要提交 `kb-cli.yaml`、`.kb-cli/`、`kb/` 等本地工作区数据；也不要为了「跑通」而修改
  `.gitignore` 放行它们。

---

## 9. 安全红线

- `kb/sources/registry.yaml` 禁止明文凭据：`_check_no_plaintext_secrets` 会拒绝
  `password`/`token`/`secret` 等字段与 `user:pass@` 形式的 URL，请用 `auth_env`。
- 任何进入 `kb/docs/`、模型或 CLI Agent 的内容都必须先经 `redact_text`。
- `kb/sources/archive/` 是未脱敏原件，**不索引、不入 Git、不给只读技能读**。
- Web 默认只绑 `127.0.0.1`（回环模式不校验令牌）；绑定非 loopback 时必须提供 `--token` /
  `KB_CLI_WEB_TOKEN`，除 `/api/health` 外的 `/api` 请求校验 `X-KB-Token` 或 Bearer。
  不要放宽为无令牌监听、CORS 通配或多用户权限，除非先改安全设计。
- 只读技能只允许 `browse` / `search` / `ast` / `fetch` / `expand` / `tags list` / `tags facets` / `source status`。
  不要在技能里教 Agent 调写命令（如 `tags retag`）或读归档目录。

---

## 10. 已知坑

- **命令命名**：提炼相关命令统一为 `extract submit|list|status|retry|cancel|worker`；
  若 `doc/` 或技能里再出现 `enhance ...` 字样即为回归，需修正。
- **契约多副本**：`kb_cli/resources/contracts/`（发行真源）、`rules/`、`doc/contracts/` 三处同名文件
  内容必须一致；改契约时三处一起改，并以打包副本为准。
- **索引迁移只覆盖列**：`open_index_db` 的快速路径只在缺列时补 DDL；新增表不会自动出现在旧库，
  必须 `--rebuild`。
- **editable 安装无前端**：见第 2 节。
- **`index.sqlite` 与 `jobs.sqlite` 的 WAL**：不要用 `rename` 覆盖正在连接的库文件，
  否则会踩 `-wal`/`-shm` 冲突；统一走事务提交。
- **`.rgignore`** 排除了 `kb_cli/web/static/` 与 `kb/`；如果你用 `rg` 做代码搜索，记得
  `rg -uu` 才能看到被忽略的构建产物。

<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.
<!-- CODEGRAPH_END -->

<!-- KB-CLI:START -->
## Knowledge Base Query Instructions (`kb-cli`)

When answering questions about this project's architecture, codebase, specs, operations, or troubleshooting:

- **Use read-only `kb-cli` Agent skills** installed under `.agents/skills/`:
  - `kb-analyze` (orchestrated progressive retrieval & 4-part evidence-backed answers)
  - `kb-browse`, `kb-search`, `kb-ast`, `kb-fetch`, `kb-expand`
- **MCP**: When the `kb-cli` MCP server is connected to this workspace, its tools can run the same read-only queries using the advertised parameters.
- **Read-only boundary**: Only invoke read-only `kb-cli` commands (`browse`, `search`, `graph`, `ast`, `fetch`, `expand`, `tags list`, `tags facets`, `source status`).
- **Forbidden**: Never read `kb/sources/archive/` or invoke write/governance commands (`init`, `sync`, `ingest`, `normalize`, `meta`, `index`, `merge`, `review`, `update`, `tags retag`, `extract`, `pipeline run`).
<!-- KB-CLI:END -->
