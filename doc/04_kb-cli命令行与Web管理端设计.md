# 04. `kb-cli` 命令行与 `kb-cli web` 本地管理端设计

> 统一可执行命令名固定为 **`kb-cli`**（避免与根目录下的 `kb/` 文件夹冲突）；本地 Web 管理端统一由 **`kb-cli web`** 启动。

---

## 1. `kb-cli` 架构定位

`kb-cli` 是一个标准 Python 包（`pyproject.toml` 注册 `kb-cli = kb_cli.cli:app`）。核心逻辑供以下入口复用。
1. **终端用户**：直接运行 `kb-cli` 完成同步、治理、更新、校验、检索与启动 Web 管理端。
2. **治理与问答 Skills**：各 `SKILL.md` 统一调用 `kb-cli <subcommand> --json`，自身不维护重复脚本。
3. **本地 Web 管理端（`kb-cli web`）**：直接 import `kb_cli.core` 提供 HTTP API，保证 CLI 与 Web 行为完全一致。
4. **本地 MCP（`kb-cli mcp`）**：从 CLI 声明生成只读工具参数，执行同一查询命令并返回 JSON 信封。

---

## 2. 完整子命令规格

```text
kb-cli [--root <workspace_path>] [--json]
├── init [--dir <path>]                                       # 初始化目录骨架、.gitignore、kb-cli.yaml、Schema 与默认配置
├── source
│   ├── list                                                  # 列出 registry.yaml 中所有数据源及双水位同步状态
│   ├── add --id <id> --type git|local_dir ...                # 注册 Git 仓库或本地文档目录
│   └── status [--source <id>]                                # 查看当前 Commit SHA、待处理/失败队列概况
│
├── sync [--repo <id> | --source <id> | --all]                # Git clone/fetch/diff + 本地目录哈希扫描（写入待处理队列）
│        [--ref <tag|sha>] [--full]                           # --ref 为独立只读快照，不推进默认分支水位
├── ingest [--changed | --doc <id> | --path <file>]           # 按知识类型的格式路由解析与脱敏
│          [--type <category/scenario>]                       # 对直接传入的文件显式指定知识类型
├── update <doc_id> --file <new_file> [--force]               # 显式替换单篇文档新版本（归档旧原件 + 防覆盖）
├── normalize [--changed | --doc <id> | --reprocess]          # 以确定性规则规整标准 doc.md
│             [--category <c1,c2>]
├── meta [--changed | --doc <id>]                             # 抽取/刷新 doc.meta.json（保留 curated）
├── validate [--doc <id>] [--strict]                          # Schema / taxonomy 组合 / 断链 / 脱敏门禁校验
├── index [--doc <id> | --rebuild]                            # 在 SQLite 单事务内刷新元数据/标签/关系/CodeGraph 并导出 catalog.json
├── pipeline run [--source <id> | --all] [--full]             # 同步、解析并校验候选，通过后写入知识库、更新索引
│                [--with-llm [--profile <id>]]                 # 入库后自动发起 Agent 知识提炼
├── extract
│   ├── submit <doc_id>... [--profile <id>] [--rerun]          # 指定单篇或多篇；已提炼文档可显式重跑
│   │          [--reference <doc_id>]...                      # 可选参考文档
│   ├── list [--doc <id>] [--status <status>]                  # 分页查询队列与历史
│   ├── status <job_id>                                       # 查看任务、阶段、尝试与事件
│   ├── retry <job_id>                                        # 按原快照重试失败任务
│   ├── cancel <job_id>                                       # 取消排队或运行任务
│   └── worker [-w <n>] [--tui | --no-tui] [--server <host:port>] [--token <token>]
│              [--once] [--max-jobs <n>] [--poll-interval <s>] [--lease-sec <n>]
│                                                             # 独立运行工作区队列消费者；--server 接入远程 Web 服务
│
├── merge <doc_id> [--job <job_id>] [--diff | --accept-proposed | --keep-human]
│                                                             # 查看或处置来源候选稿或指定提炼候选
├── review <doc_id> [--status draft|reviewed|published|deprecated]
│                   [--note "..."] [--owner <name>] [--lock | --unlock]
│
├── browse [--category <c1,c2>] [--scenario <s1,s2>]          # 目录路由（查 index.sqlite 元数据/标签）
│          [--tag-type <tt>] [--tags <t1,t2>] [--owner <o>]
│          [--status published]
│          [--include-needs-review | --exclude-needs-review]  # 默认读取 kb-cli.yaml 配置（默认 true）
├── search <query> [--category <c1,c2>] [--scenario <s1,s2>]  # 先按分类/标签/实体/关联缩圈，再对候选 doc.md 定向 rg(ripgrep)
│          [--tag-type <tt>] [--tags <t1,t2>] [--entity <e>]  # 多关键词自动做文件/章节级交集并按标题+标签+命中数排序
│          [--related-to <doc_id>]                            # 仅在指定文档的关联邻域内检索
│          [--status published] [--top-k 10]
│          [--include-needs-review | --exclude-needs-review]
│          [--regex]                                          # 将 <query> 作为正则表达式传给 rg
├── codegraph <symbol_or_query>                               # 代码类结构化检索（AST 符号定义、调用链、表读写、配置引用）
│             [--mode symbol|callers|callees|refs|tables|config]
│             [--repo <id>] [--lang java|sql|shell|plsql] [--depth 2]
│             [--include-needs-review | --exclude-needs-review]
├── fetch <doc_id> [--section <anchor> | --lines A-B]         # 精确按章节或行号拉取最新原文片段（持共享读锁）
│         [--revision <N>] [--with-meta]                      # 传入 --revision 时校验版本一致，防止并发更新读错行
│         [--include-needs-review | --exclude-needs-review]
├── expand <doc_id> [--depth 1] [--direction both|out|in]     # 沿显式 relations 扩展（--include-entity-candidates 附带共享实体候选）
│          [--include-entity-candidates]
│          [--include-needs-review | --exclude-needs-review]
│
├── mcp                                                      # 使用 --root 绑定工作区，通过 stdio 提供只读查询（可选依赖）
└── web [--host <host>] [--port <port>] [--token <token>] [--open]
                                                              # 默认 127.0.0.1；绑定非 loopback 必须带 token
                                                              # token 也可由 KB_CLI_WEB_TOKEN 提供
```

### 2.1 工作区配置（`kb-cli.yaml`）

```yaml
version: "1.1"
web:
  port: 8765
pipeline:
  chunk_size: 50                      # 每个分块的文件数；待处理文件超过它或存在在线 Worker 时走分块并行
  chunk_timeout_sec: 1800             # 分块等待的「无进展」超时，超时返回 SYNC_CHUNK_TIMEOUT
search:
  include_needs_review: true          # 默认可检索待审核知识；设为 false 则检索默认排除 needs_review
llm:
  provider: "openai_compatible"
  base_url: "http://127.0.0.1:8000/v1" # 问答模型接口
  model: "gpt-4o-mini"
  api_key_env: "KB_LLM_API_KEY"        # 仅从环境变量读取，严禁明文写入
  timeout_sec: 60
enhancement:
  max_concurrent_jobs: 1
  profiles:
    project-knowledge:
      agent: pi
      model: "openai/gpt-4o-mini"
      startup_prompt: |
        从输入材料提取可独立引用的业务规则、实现约束和待确认项。
        若资料互相冲突，分别列明出处及其影响。
      skills:
        - extract-project-knowledge
        - verify-source-evidence
      timeout_sec: 1800
      max_attempts: 3
    design-knowledge:
      agent: pi
      model: "openai/gpt-4o-mini"
      startup_prompt: |
        提炼技术决策、组件边界和接口依赖，列出各项决策的适用条件与依据。
      skills:
        - extract-project-knowledge
        - verify-source-evidence
      timeout_sec: 1800
      max_attempts: 3
```

示例中的 Skill ID 对应内置提炼技能。工作区可在 `skills/extraction/<skill_id>/SKILL.md` 自定义技能，同名工作区技能优先。Web 与 YAML 可增删、排序配置中的 Skill 组合。修改 Skill 文件后，下次提交使用更新后的内容指纹。Agent 可选项由服务端注册，模型凭据由 Worker 运行环境提供。

`rules/taxonomy.yaml` 中，需求说明书可绑定 `project-knowledge`，技术方案可绑定 `design-knowledge`。用户手动选择的配置以及命令中的 `--profile` 优先于类型绑定。类型配置与格式路由见[数据治理设计](./03_数据治理与更新机制设计.md#2-知识类型与解析器配置)。

提炼命令示例：

```bash
kb-cli pipeline run --source local-product-docs --with-llm
kb-cli enhance worker
kb-cli enhance submit product-requirement-expense --profile project-knowledge --rerun
kb-cli enhance status <job_id> --json
```

整链默认做确定性治理，随后可通过 `enhance submit` 手动发起知识提炼。添加 `--with-llm` 会在入库后自动发起这项功能。发起结果逐篇返回 `doc_id`、`job_id`（已受理或有活动任务时）和跳过或失败原因。任务执行状态通过 `enhance status` 查询，整链调用同时返回确定性治理结果。

---

## 3. 统一输出协议与退出码

### 3.1 `--json` 结构化响应契约（供 Agent 与自动化消费）

公共外层结构：

```json
{
  "ok": true,
  "command": "search",
  "generation_id": 42,
  "degraded_sources": [],
  "data": { "...": "..." },
  "warnings": [],
  "errors": []
}
```

> **`degraded_sources`（数据源健康摘要）**：所有只读查询响应统一携带当前查询范围内存在未完成失败项或未支持格式的来源列表 `[{ "source_id", "failed_count", "unsupported_count", "last_error" }]`，让 Agent 零命中时能可靠区分“知识库无匹配”与“数据源处理失败”。

核心只读命令 `data` 字段冻结规范：

| 命令 | `data` 核心字段 | 错误语义（`errors[].code`） |
|---|---|---|
| **`browse`** | `{ "total": int, "include_needs_review": bool, "docs": [{ "doc_id", "title", "category", "scenario", "summary", "status", "update_state", "revision", "owner", "updated_at" }] }` | `INDEX_NOT_READY`、`INDEX_REBUILDING` |
| **`search`** | `{ "query": str, "mode": "scoped_rg\|regex", "candidate_docs": int, "include_needs_review": bool, "hits": [{ "doc_id", "title", "category", "scenario", "tags", "revision", "content_hash", "status", "update_state", "match_type": "entity\|rg\|regex", "heading", "anchor", "start_line", "end_line", "matched_lines": [int], "snippet", "score" }] }` | `INDEX_NOT_READY`、`INVALID_REGEX` |
| **`codegraph`** | `{ "query": str, "mode": str, "symbols": [{ "symbol_id", "doc_id", "repo_id", "commit_sha", "file_path", "lang", "kind", "qualified_name", "signature", "start_line", "end_line" }], "edges": [{ "source_symbol_id", "edge_type", "target_symbol_id", "target_name", "resolution_status": "resolved\|unresolved", "commit_sha", "file_path", "line_no", "col_no" }] }` | `INDEX_NOT_READY`、`CODEGRAPH_NOT_READY`、`SYMBOL_NOT_FOUND` |
| **`fetch`** | `{ "doc_id", "path", "revision", "content_hash", "status", "update_state", "section", "start_line", "end_line", "content", "meta": { ... } }` | `DOC_NOT_FOUND`、`REVISION_MISMATCH`（附最新 `current_revision`）、`SECTION_NOT_FOUND` |
| **`expand`** | `{ "doc_id", "explicit_relations": [{ "direction", "relation_type", "target_doc_id", "title", "category", "status", "update_state", "note" }], "shared_entity_candidates": [{ "entity", "target_doc_id", "title", "category" }] }` | `DOC_NOT_FOUND`、`INDEX_NOT_READY` |

> **可见性口径统一**：`browse`、`search`、`fetch`、`expand`、`codegraph` 统一遵循 `kb-cli.yaml` 中的 `search.include_needs_review` 配置（默认 `true`，设为 `false` 时所有只读接口一致过滤待审核文档，除非显式传入 `--include-needs-review`）。

`browse` 和 `search` 默认查找草稿、已审核和已发布文档。需要限定状态时显式指定 `--status`，例如 `--status published`。旧配置中的 `search.default_status` 不参与筛选。文档的审核状态和本次更新是否待复核分别通过 `status` 和 `update_state` 返回。

### 3.2 标准退出码

| 退出码 | 含义 | 典型用途 |
|---|---|---|
| `0` | 成功 | 正常完成 |
| `1` | 参数错误或运行时异常 | 缺配置、Git 认证失败、文件不存在 |
| `2` | 质量门禁未通过（`kb-cli validate`） | 接入 Git CI 阻塞不合规 PR 合入 |
| `3` | 存在人工锁冲突（`pending_merge`） | 提醒人工执行 `kb-cli merge` 或在 `kb-cli web` 处理 Diff |

---

## 4. 本地 Web 管理端设计（`kb-cli web`）

安装 wheel 后，运行 `kb-cli web --open` 启动管理端。FastAPI 同时提供 API 和前端页面。页面从本地 SQLite 任务库与工作区文件读取状态，由独立 Worker 执行提炼。

> **单机安全与并发约束**：
> - **仅监听回环地址（无登录鉴权）**：首版固定绑定 `127.0.0.1`，严格限定单机单用户本地使用，不设登录、Token 或角色权限体系，不对外网/局域网暴露。
> - **乐观锁防覆盖**：`PUT /api/docs/{doc_id}` 与 `POST /api/docs/{doc_id}/merge` 必须携带 `expected_revision`；正式正文修改以及 `.proposed` 候选稿的生成/替换/清除均会递增 `revision`，若磁盘上的 `revision` 已变更则返回 `409 Conflict`，防止旧浏览器标签页覆盖新修改或误合并已被替换的候选稿。
> - **状态与文件并发**：队列状态通过短 SQLite 事务提交。配置保存、文档发布与合并使用工作区锁（`.kb-cli.lock`），Agent 执行期间可继续编辑、上传和查看其他文档。
> - **上传、编辑与渲染安全**：`POST /api/docs/{doc_id}/upload` 校验文件名防路径穿越并限制单文件体积；Web 手工编辑与合并保存落盘前同样执行 `validate` 脱敏漏检；前端 Markdown 渲染禁用原始 `<script>`/内联事件（`DOMPurify` 清洗），Mermaid 启用 `securityLevel: 'strict'`。

### 4.1 前端技术栈与工程结构

前端源码位于 `web/`。本地开发和打包需要 Node.js 20 或更高版本及 npm。

**本地开发**。在仓库根目录执行以下命令。若工作区尚未初始化，先运行 `uv run kb-cli init`。

```sh
# 终端 1：启动工作区 API
uv run kb-cli web --port 8765

# 终端 2：从源码启动 Vite，修改 Vue 组件后页面会热更新
npm --prefix web ci
npm --prefix web run dev -- --open
```

浏览器访问 Vite 输出的地址，默认是 `http://127.0.0.1:5173`。Vite 将 `/api` 请求转发给 FastAPI。如果后端使用其他端口，在启动 Vite 时用 `KB_CLI_WEB_PORT` 指定该端口。

**打包发布**。运行 `uv build`。源码包包含 `web/` 下的构建输入，wheel 构建按 `package-lock.json` 安装依赖并重新编译，将产物放入 wheel 的 `kb_cli/web/static/`。FastAPI 提供这些文件并将 SPA 页面路由回退到 `index.html`。安装 wheel 后运行管理端只需要 Python 环境。生成的静态资源和 TypeScript 构建缓存由 Git 忽略。

- **构建与核心框架**：`Vite 5+` + `Vue 3`（`<script setup>` + TypeScript）+ `vue-router`（Hash 或 History 模式，配合 FastAPI fallback）+ `pinia`（全局工作区状态、当前 `config_revision`、Worker 心跳与轮询管理）。
- **UI 组件库**：`Naive UI`（`NConfigProvider`、`NLayout`、`NLayoutSider`、`NMenu`、`NTree`、`NDataTable`、`NForm`、`NTabs`、`NSplit`、`NDrawer`、`NModal`、`NTag`、`NMessage`）。
- **代码/文本与 Diff 编辑器**：`Monaco Editor`（通过 `monaco-editor` + `vite-plugin-monaco-editor` 或按需 Worker 加载）：
  - **Markdown / YAML 源码编辑**：使用 `MonacoEditor`（`markdown` / `yaml` 语法高亮、行号、搜索替换）。
  - **冲突合并与变更预览**：使用 `MonacoDiffEditor`（左右双栏只读/可编辑 Diff，用于 `.proposed` 人工锁合并、Agent `job_id` 候选合并，以及配置中心保存前的 YAML 变更预览）。
- **Markdown 渲染与图表**：`markdown-it` + `highlight.js`（代码高亮）+ `DOMPurify`（HTML XSS 清洗）+ `mermaid`（`securityLevel: 'strict'`）。

### 4.2 页面导航、路由与核心交互设计

整体采用 Naive UI `NLayout` 经典后台布局：**左侧可折叠主导航（`NMenu`）+ 顶部状态栏（工作区路径、Worker 在线心跳指示灯、全局搜索快捷键）+ 主内容区**。

| 路由 | 页面名称 | 核心 Naive UI / Monaco 组件 | 关键交互流程 |
|---|---|---|---|
| `/sources` | **数据源与同步面板** | `NDataTable` + `NDrawer`（日志/变更清单） | 展示 `registry.yaml` 数据源、`commit_sha`、上次同步时间与 `degraded_sources`；点击“拉取并增量治理”调用 `POST /api/sources/{id}/sync`，在抽屉实时展示新增/修改/重命名/删除及 `unsupported` 清单；提供“配置数据源”跳转 `/config?tab=sources`。 |
| `/catalog` | **知识目录与检索工作台** | `NSplit`（左 `NTree` 动态分类树 + 右 `NDataTable`）+ 顶部筛选栏 | 按 `taxonomy.yaml` 渲染动态分类树；顶部支持 `owner`、`status`、`update_state`、`llm_processing_state`、`tag_type`、`tags`、`source_id` 组合筛选与 `rg` 即时搜索（`/api/search` 命中行号高亮）；支持多选文档后弹窗选择“按类型默认绑定”或“显式指定 Profile”批量提交 `POST /api/enhancement/jobs`，逐篇返回 `queued`/`already_active`/`already_current`/冲突提示。 |
| `/docs/:docId` | **双栏预览与在线维护** | `NSplit`（左预览/Monaco + 右 `NTabs` 元数据/提炼/关联） | **左栏**：默认展示 `DOMPurify` 清洗后的 Markdown + Mermaid + `./assets/` 图片；点击“编辑源码”切换为 `MonacoEditor`（保护 `<!-- kb-cli:enhancement:start/end -->` 边界），保存携带 `expected_revision`（`409` 时弹窗提供刷新对照或另存草稿）。<br>**右栏 Tab 1（元数据与版本）**：`NForm` 编辑分类、标签、`owner`、`status`、`lock_human_edits`、`curated.notes`；“上传新版本”通过 `NUpload` 调 `POST /api/docs/{doc_id}/upload`。<br>**右栏 Tab 2（Agent 提炼）**：展示 `llm_processing_state`、`last_applied` 与最近任务进展，支持选择 Profile 发起/重跑或一键跳转 Diff 合并。<br>**右栏 Tab 3（跨类关联 & CodeGraph）**：展示 Outgoing/Incoming 关联一键跳转，代码类文档内嵌 `GET /api/codegraph` 调用链/表读写/配置引用列表；可一键跳转全局图谱并聚焦当前文档。 |
| `/graph` | **关联与图谱** | Canvas 力导向图 + 图例/关系类型过滤 + 右侧详情面板 | 聚合 `doc_relations` 与 CodeGraph 已解析边（`declares` 边把符号挂到所属文档），支持“全部 / 文档关联 / 代码图谱”三种范围、标题/符号/路径搜索、分类与标签过滤、节点数上限与关系类型开关；画布支持缩放、平移、拖拽、悬停高亮与双击聚焦，点击节点在右侧查看元数据、邻接关系并跳转文档详情。 |
| `/quality` | **质量与更新待办看板** | `NTabs`（校验报错 / 待复核 / 待合并 / 已废弃）+ `NModal`（`MonacoDiffEditor`） | 集中展示 `GET /api/reports/validation` 与待处理条目；支持单篇重跑治理（`POST /api/governance/run`）。点击 `pending_merge` 弹出全屏 `NModal` 嵌入 `MonacoDiffEditor`：左栏为当前线上 `doc.md`（若同时存在上游 `.proposed` 与 Agent `job_id` 候选，优先引导先合并上游 `.proposed`），右栏为候选稿，支持“采纳候选 / 保留人工 / 手工编辑合并结果”提交 `POST /api/docs/{doc_id}/merge`（校验 `expected_revision`）。 |
| `/jobs` | **提炼任务队列** | `NDataTable` + `NDrawer`（任务详情与阶段事件流） | 按 `doc_id` 与 `status` 筛选，顶部显示最近 Worker 心跳状态；页面定时轮询 `GET /api/enhancement/jobs` 刷新摘要，点击任务打开 `NDrawer` 通过 `after_event` 游标增量拉取阶段事件与失败堆栈，支持“重试”（`retry`）、“取消”（`cancel`）与跳转 `/docs/:docId`。 |
| `/config` | **工作区配置中心** | `NTabs`（数据源 / 知识类型与解析 / Agent 提炼 / 检索与 Web）+ `NModal`（`MonacoDiffEditor` YAML 预览） | 表单直接映射 3 份 YAML（`sources`/`taxonomy`/`workspace`），每页显示文件路径与当前 `config_revision`；其中 **Agent 提炼启动提示词** 与 **高级 YAML 预览** 使用 `MonacoEditor` / `MonacoDiffEditor`。点击保存前先调 `POST /api/config/{config_id}/validate` 预览 YAML Diff 与生效范围，确认后调 `PATCH /api/config/{config_id}` 写盘；若 `409` 冲突则保留表单草稿并提示刷新对比。 |

### 4.3 本地 HTTP API 契约

| Method & Path | 职责 | 底层复用 |
|---|---|---|
| `GET /api/sources` | 获取数据源列表与同步状态 | `kb_cli.core.sync` |
| `POST /api/sources/{id}/sync` | 触发指定数据源拉取/扫描与增量治理 | `kb_cli.core.pipeline` |
| `GET /api/catalog` | 获取筛选后的目录清单及工作区分类树，支持 `llm_processing_state` 过滤 | 索引与类型配置 |
| `GET /api/search` | 分类/标签/实体缩圈 + 定向 `rg` 正文检索 | `kb_cli.core.search` |
| `GET /api/docs/{doc_id}` | 获取正文、元数据、上游候选稿、双向关联、`llm_processing_state` 与最近提炼任务摘要 | 文档存储与任务查询 |
| `PUT /api/docs/{doc_id}` | 保存正文/元数据编辑（校验 `expected_revision` 防覆盖）并自动事务刷新索引 | `kb_cli.core.store + index` |
| `POST /api/docs/{doc_id}/upload` | 上传新版本原件（路径/大小校验），归档旧件至本地 `sources/archive/` 并触发单篇增量治理 | `kb_cli.core.update` |
| `POST /api/docs/{doc_id}/merge` | 校验 `expected_revision` 后合并或驳回候选，有 `job_id` 时处理指定 Agent 候选 | 治理合并服务 |
| `GET /api/codegraph` | 查询代码符号定义、调用链与表/配置引用图 | `kb_cli.core.codegraph` |
| `GET /api/graph` | 聚合文档关联与代码符号关系，返回可渲染的节点/边、统计与筛选项（支持 `scope`、`q`、`category`、`tags`、`relation_types`、`edge_types`、`limit`） | 索引 `doc_relations` + `code_symbols`/`code_edges` |
| `GET /api/reports/validation` | 获取最新质量校验与更新待办清单 | `kb_cli.core.validate` |
| `POST /api/governance/run` | 对单篇文档或目录重跑指定治理阶段 | `kb_cli.core.pipeline` |
| `GET /api/config/{config_id}` | 从磁盘读取实际配置及 `config_revision`，返回表单所需的关联选项 | 工作区配置加载器 |
| `POST /api/config/{config_id}/validate` | 校验表单草稿，返回字段错误、YAML 变更预览与生效范围 | 工作区配置校验器 |
| `PATCH /api/config/{config_id}` | 按文件版本校验修改、写回本地 YAML 并读回确认 | 工作区配置写入器 |
| `POST /api/enhancement/jobs` | 提交单篇或多篇文档，受理后返回 `202` 与逐篇结果 | 队列提交服务 |
| `GET /api/enhancement/jobs` | 按 `doc_id`、`status` 分页列出任务，附 Worker 心跳摘要 | 队列查询服务 |
| `GET /api/enhancement/jobs/{job_id}` | 获取任务详情、候选 Diff、增量阶段事件（`after_event`） | 队列查询服务 |
| `POST /api/enhancement/jobs/{job_id}/retry` | 对失败任务按原快照受理新任务，返回新 `job_id` | 队列提交服务 |
| `POST /api/enhancement/jobs/{job_id}/cancel` | 取消排队任务或请求终止正在运行的任务 | 队列控制服务 |

提交请求体包含 `docs: [{doc_id, expected_revision}]`、可选 `profile_id` 与 `reference_doc_ids`，以及 `mode: submit|rerun`。请求使用 `Idempotency-Key` 重放原受理结果。批量结果逐篇返回 `queued`、`already_active`、`already_current` 或错误码，成功受理的文档可独立执行。文档版本冲突单篇返回 `409`，批量在相应条目中标明冲突及当前版本。

---

## 5. 配置中心与生效机制

### 5.1 本地 YAML 与可视化表单

工作区的持久化配置以**本地 YAML 文件为唯一信源**。CLI、Web 和 Worker 通过同一个工作区配置加载器读取文件。`kb-cli init` 把默认值和示例配置写入对应文件，初始化后的操作直接使用这些文件。CLI 参数可覆盖当次操作。模型密钥和 Git 凭据等通过 YAML 中配置的引用名从运行环境解析。任务库记录任务及其执行快照。

| 配置文件 | Web 配置分组 | 可视化编辑 |
|---|---|---|
| `sources/registry.yaml` | 数据源 | 新建、编辑、删除 Git 与本地数据源。编辑仓库地址、分支、凭据引用、稀疏目录、本地路径和路径映射。通过类型选择器绑定分类，支持输入示例路径预览匹配结果。 |
| `rules/taxonomy.yaml` | 知识类型与解析 | 在分类树中管理类别、类型和显示名称。按文件格式编辑解析器路由，选择模板和提炼配置，配置 CodeGraph、脱敏及来源类型。可编辑文件名版本归一规则和冲突策略。 |
| `kb-cli.yaml` | Agent 知识提炼 | 使用 `Monaco Editor` 编辑启动提示词，增删与排序工作区 Skill，选择 Agent、模型及超时、重试、并发参数。可查看引用该配置的所有知识类型。 |
| `kb-cli.yaml` | 检索、问答与 Web | 编辑检索默认值、审核可见性、问答模型地址与参数、凭据引用、Web 默认端口等设置。 |

所有可配置字段都提供表单控件。以同一文件为目标的表单分组修改各自的字段，并提供 YAML 变更预览。每页标注所编辑的工作区文件及其版本。目录树、解析器和 Skill 的选择项来自当前 YAML 与工作区已注册能力。选择需要引用另一文件的条目时，界面展示引用对象及其配置入口。配置 API 用 `workspace` 定位 `kb-cli.yaml`，用 `sources` 定位 `sources/registry.yaml`，用 `taxonomy` 定位 `rules/taxonomy.yaml`。

### 5.2 保存与生效

1. **从实际文件打开。** 服务端读取磁盘内容，用文件内容哈希生成 `config_revision`。用户直接编辑 YAML 后，刷新页面即可看到新值。配置文件缺失或内容无效时显示文件名、定位信息与错误原因，受影响的新操作报告配置错误。
2. **校验并写回。** 保存请求包含 `expected_config_revision` 和字段变更。后端在工作区锁内重读 YAML，检查文件版本、字段值和跨文件引用，例如数据源路径映射指向的知识类型、类型指向的提炼配置。校验成功后保留未编辑字段及其注释，原子替换目标 YAML，读回确认并返回写盘后的 `config_revision`。版本冲突返回 `409` 并保留页面草稿以便对照，配置不合法或写盘失败时明确报错。
3. **由实际执行路径应用。** Web 与 CLI 发起新操作时读取已保存的配置版本，Worker 在下一轮领取任务时读取工作区运行参数。保存成功后，分类名称、类型树等界面配置通过重新读取生效。搜索、问答、数据源映射及解析规则分别用于下一次对应操作。启动提示词、Skill 组合和类型绑定用于之后新发起的提炼任务，已经入队的任务按其快照执行。
4. **展示具体影响。** 保存结果显示文件路径、已保存版本和生效时机。数据源或解析规则的更改应用到下一次同步或入库，页面提供同步或重跑入口以处理存量文档。Web 端口在下次启动时读取，页面标明何时启用新端口。

每次保存写回一个 YAML 文件。涉及多个文件的新增或修改时，配置中心可在各步骤间跳转，使用已保存的对象作为引用选项。例如先保存新的提炼配置，再在类型表单中绑定，最后在数据源表单中选择该类型。

### 5.3 验收

| 场景 | 可观察结果 |
|---|---|
| Web 修改数据源映射 | 保存后的 `sources/registry.yaml` 包含新规则。CLI 下一次同步按新规则确定知识类型。 |
| Web 修改解析路由与类型绑定 | `rules/taxonomy.yaml` 包含新值。下一次入库选择新的解析器，新提炼任务采用新绑定。 |
| Web 修改提示词、Skill 或检索 | `kb-cli.yaml` 包含新值。新任务记录新版提炼配置，下一次查询采用更新后的默认检索参数。 |
| 直接编辑 YAML | 已运行的 Web 刷新后显示新值，下一次对应操作使用同一个版本。Web 重启后读取的值一致。 |
| 冲突或写入失败 | 旧版本页面保存时显示冲突。无效引用与文件不可写时页面报告错误，磁盘保持原有配置。 |
