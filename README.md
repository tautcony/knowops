# kb-cli · KnowOps Lite

> **File-First Knowledge Base CLI with CodeGraph and Scoped Ripgrep Search.**

`kb-cli` 把散落在 Git 仓库、本地目录、导出文件里的代码、产品文档、日志、测试与发布记录，
治理成**可直接用 Git 管理**的 Markdown 知识库，并提供一个 CLI、一个本地 Web 管理端，
以及一组供 AI Agent 只读查询的技能。

- 知识真源就是磁盘上的 `kb/docs/<...>/doc.md` + `doc.meta.json`，天然支持 Diff、PR 评审与回滚。
- 核心只用 Python + SQLite + [ripgrep](https://github.com/BurntSushi/ripgrep)，不需要向量库、消息队列或外部数据库
  （代码解析另用 tree-sitter / sqlglot，Web 端为 FastAPI + Vue）。
- 检索走「**结构化缩圈 → 定向 `rg`**」：先用分类/标签/实体/关联缩小候选文档，再在候选 `doc.md` 上直接搜索，
  因此任意长度的中文词（含 2 字词）、错误码、配置键都能精确命中，且永远读磁盘上的最新原文。
- 代码类内容（Java / SQL / Shell / PKG\PRC / Python / JS-TS / Vue …）额外构建 **CodeGraph**：
  符号定义、调用链、表读写、配置引用，用于追查实现链路而不是靠文本切片猜。

---

## 1. 安装

要求 **Python ≥ 3.10**、Python 包管理器 [uv](https://docs.astral.sh/uv/)（或 pip）。
仅在**从源码构建带前端的 wheel** 时需要 **Node.js ≥ 20 + npm**。

```bash
git clone <this-repo> kb-cli && cd kb-cli

# 开发式安装（可编辑）
uv venv
uv pip install -e .
uv run kb-cli --help

# 或者直接用 pip
pip install -e .
```

打包发布（会把 `web/` 前端编译进 wheel 的 `kb_cli/web/static/`）：

```bash
uv build          # 构建过程中自动执行 npm ci + vite build，需要 npm 可用
```

> 可编辑安装（editable）**不会**编译前端。此时 `kb-cli web` 只提供 API，页面需要用 Vite 开发服务器访问，
> 见 [第 7 节](#7-本地-web-管理端)。

---

## 2. 五分钟快速开始

在任意一个空目录里初始化工作区（`kb-cli init` 会生成目录骨架、`kb-cli.yaml`、`rules/`、
`.gitignore`、`.agents/skills/` 与 `AGENTS.md`）：

```bash
mkdir my-kb && cd my-kb
kb-cli init
```

注册数据源（`git` / `local_dir` / `upload` 三种类型）：

```bash
# 本地文档目录
kb-cli source add --id docs --type local_dir --path ../product-docs \
  --category product_doc --scenario requirement_spec

# Git 代码仓（凭据只写环境变量名，不要写明文）
kb-cli source add --id core --type git --url git@git.example.com:team/core.git \
  --branch main --category code
```

一条命令跑完确定性治理链路（同步 → 解析脱敏 → 标准化 → 元数据 → 校验 → 建索引）：

```bash
kb-cli pipeline run --all
```

然后就可以检索、阅读、起 Web 管理端：

```bash
kb-cli browse --category product_doc,code
kb-cli search "限流" --top-k 5 --json
kb-cli fetch <doc_id> --with-meta
kb-cli web --open
```

---

## 3. 治理流水线

`pipeline run` 只是把下面这些步骤按顺序串起来；每一步都可以单独执行、单独重跑。

| 阶段 | 命令 | 作用 |
|---|---|---|
| 同步 | `kb-cli sync [--source <id> \| --all] [--ref <tag/sha>] [--full]` | Git clone/fetch/diff 与本地目录哈希扫描，把变更写入待处理队列 |
| 解析 | `kb-cli ingest [--doc <id> \| --path <file> --type code/java]` | 按 `rules/taxonomy.yaml` 的格式路由分发解析器，**落盘前完成脱敏**，并抽取 CodeGraph |
| 标准化 | `kb-cli normalize [--doc <id> \| --reprocess] [--category c1,c2]` | 用确定性规则把解析结果规整为统一 `doc.md` 排版 |
| 元数据 | `kb-cli meta [--doc <id>]` | 生成/刷新 `doc.meta.json`（保留 `curated` 人工区，人工锁时落到 `.proposed`） |
| 校验 | `kb-cli validate [--doc <id>] [--strict]` | Schema、taxonomy 组合、章节行号、断链、脱敏漏检 |
| 建索引 | `kb-cli index [--doc <id> \| --rebuild]` | 单事务内刷新 SQLite 索引与 CodeGraph，导出 `catalog.json` |
| 编排 | `kb-cli pipeline run [--source <id> \| --all] [--full] [--with-llm [--profile <id>]]` | 串起以上步骤；`--with-llm` 在入库后再自动发起知识提炼任务 |

失败语义：解析失败会记录 `last_error` 并返回 `INGEST_FAILED`；存在人工锁冲突时返回退出码 `3`，
提示你执行 `kb-cli merge <doc_id>` 处理 `.proposed` 候选稿。

### 分块并行同步

待处理文件数超过 `pipeline.chunk_size`，或本机有在线 Worker 时，`pipeline run` 会把文件切成
多个分块交给 Worker 并行处理（没有在线 Worker 时退化为本地线程池）：

- `pipeline.chunk_size`：每块文件数，默认 `50`；
- `pipeline.chunk_timeout_sec`：等待分块完成时允许的「无进展」时长，默认 `1800` 秒，超时返回 `SYNC_CHUNK_TIMEOUT`；
- 所有 Worker 都离线超过 30 秒时中止并返回 `SYNC_CHUNK_WORKERS_GONE`，避免任务永远停在 `running`。

注意：分块路径按块各自校验、各自提交，**不保证跨块的全局原子性**（单块内仍然是「校验通过才落盘」）。
需要严格的全量原子提交时，把 `chunk_size` 调大（或停掉 Worker）走单块路径。

---

## 4. 命令总览

```text
kb-cli [--root <workspace>] [--json] <command>

初始化与技能
  init [--dir <path>] [--skills-dir <rel>] [--no-skills]
                                           初始化工作区（幂等，不覆盖已有文件）
  skills update                            更新 .agents/skills/ 与 AGENTS.md 的 kb-cli 区块

数据源
  source list                              列出数据源与待处理/失败计数
  source add --id <id> --type git|local_dir|upload ...
  source status [--source <id>]            查看 fetched/processed commit 双水位

治理
  sync / ingest / update / normalize / meta / validate / index
  update <doc_id> --file <new_file> [--force]   显式替换单篇文档（归档旧原件）
  merge <doc_id> [--diff | --accept-proposed | --keep-human | --job <job_id>]
                [--reject] [--expected-revision <n>]
  review <doc_id> [--status ...] [--owner ...] [--lock | --unlock]
  pipeline run [...]
  tags retag [--doc <id>] [--force]             基于规则重算 kb/docs/ 标签

知识提炼（异步队列 + CLI Agent）
  extract submit <doc_id> [--profile <id>] [--ref <doc_id>] [--rerun]
  extract list [--doc <id>] [--status <status>]
  extract status <job_id> [--after-event <n>]
  extract retry <job_id>
  extract cancel <job_id>
  extract worker [--once] [--max-jobs <n>] [--lease-sec <n>]
                 [-w <n>] [--tui/--no-tui] [--server <host:port>] [--token <token>]

只读查询（Agent 与人都用这一组）
  browse   按分类/场景/标签/预设视角（--preset）/负责人/状态筛选；支持 --tag-mode、--exclude-tags、--include-symbols
  search   缩圈后定向 rg；支持 --regex、--entity、--related-to、--preset、--tags、--exclude-tags、--top-k
  tags list / tags facets                        查看标签体系、视角预设与命名空间分面统计
  codegraph <symbol> --mode symbol|callers|callees|refs|tables|config
  fetch <doc_id> [--file doc.md|extraction.md] [--section <anchor> | --lines A-B] [--revision <n>] [--with-meta]
expand <doc_id> [--depth 1] [--direction both|out|in] [--include-entity-candidates] [--include-rejected]

本地服务
  mcp      通过 stdio 提供同一组只读查询（需安装 mcp extra）
  web [--host <host>] [--port <port>] [--token <token>] [--open]   默认仅监听 127.0.0.1
```

### 输出协议与退出码

所有命令加 `--json` 都会输出统一信封，便于 Agent 与脚本消费：

```json
{
  "ok": true,
  "command": "search",
  "generation_id": 42,
  "degraded_sources": [],
  "data": { "hits": [] },
  "warnings": [],
  "errors": []
}
```

| 退出码 | 含义 |
|---|---|
| `0` | 成功 |
| `1` | 参数错误或运行时异常（缺配置、Git 认证失败等） |
| `2` | 质量门禁未通过（`validate --strict`），可用于 CI 阻塞合入 |
| `3` | 存在人工锁待合并冲突（`pending_merge`） |

`degraded_sources` 会出现在所有只读查询里，用于区分「知识库确实没有匹配」和「某个数据源同步/解析失败」。

---

## 5. 工作区目录

```text
my-kb/
├── kb-cli.yaml                  # 检索默认值、分块流水线、Web 端口、提炼 profile
├── .gitignore
├── .kb-cli/                     # 任务库 jobs.sqlite、输入快照、候选产物（不入 Git）
├── kb/
│   ├── sources/
│   │   ├── registry.yaml        # 数据源注册表（入 Git，禁止明文密钥）
│   │   ├── sync-state.json      # 同步双水位与待处理队列（不入 Git）
│   │   ├── sync-jobs.json       # 分块同步任务状态（不入 Git）
│   │   ├── git/<source_id>/     # Git 工作副本
│   │   ├── files/<source_id>/   # upload 源的默认落盘目录（local_dir 源直接读原路径）
│   │   ├── staging/             # 解析/标准化中间产物，校验通过后才落 kb/docs/（不入 Git）
│   │   └── archive/<doc_id>/    # 覆盖更新时的历史原件（允许未脱敏，不入 Git、不进索引）
│   ├── docs/<category>/<scenario>/<doc_id>/
│   │   ├── doc.md               # 标准化正文（已脱敏，入 Git）
│   │   ├── doc.meta.json        # 元数据（机生字段 + curated 人工区，入 Git）
│   │   ├── doc.md.proposed      # 人工锁冲突时的候选正文（不入 Git）
│   │   ├── doc.meta.proposed.json # 人工锁冲突时的候选机生元数据（不入 Git）
│   │   └── assets/              # 架构图/截图等本地资源
│   ├── edge-reviews.json        # 共享人工关联审阅/驳回决定（入 Git）
│   └── index/                   # 派生索引，可随时重建（不入 Git）
│       ├── index.sqlite         # 元数据/标签/实体/关联/提炼引用依赖/CodeGraph
│       └── catalog.json         # 带 generation_id 的目录快照
├── rules/                       # init 从打包契约复制：meta.schema.json、index_schema.sql、taxonomy.yaml、registry.example.yaml、templates/
├── reports/                     # 同步与校验报告（不入 Git）
├── .agents/skills/              # init 释放的只读查询技能（kb-browse / kb-search / ...）
└── AGENTS.md                    # 给工作区内的 Agent 的查询指令
```

`kb/docs/`、`kb/edge-reviews.json`、`rules/`、`kb-cli.yaml` 与 `kb/sources/registry.yaml` 是要提交到 Git 的资产；
`kb/sources/git|files|archive|staging`、`kb/sources/sync-state.json`、`kb/sources/sync-jobs.json`、
`kb/index/`、`.kb-cli/`、`reports/`、`*.proposed` 全部被 `.gitignore` 隔离。
旧版 `.kb-cli/edge-reviews.json` 会在首次索引或关系审阅写入时迁移到 `kb/edge-reviews.json`；若两者同时存在，canonical 文件优先。`index --rebuild` 会从该文件重新投影决定。文件损坏时审阅写入返回 `EDGE_REVIEWS_CORRUPT`，并将原始字节备份到 `.kb-cli/edge-reviews.corrupt.json`。Token Web 模式使用共享身份 `workspace_shared_principal`，不会记录具体用户身份。
新克隆一个知识库后，`kb-cli index --rebuild` 可以仅凭 `kb/docs/` 重建文档索引；
CodeGraph 依赖源码，需要先 `kb-cli sync`。

从旧版升级后，首次打开 Web 文档详情会迁移 SQLite 表结构；关系图投影仍需显式刷新。升级窗口内文档详情、关联图谱和 `kb-cli expand` 会继续显示已保存的关系，`graph` 与 knowledge edges/paths 查询会返回 `GRAPH_PROJECTION_PENDING`。运行 `kb-cli index` 后即可查询图关系；关系写操作会在独占锁内先补齐投影再执行。

---

## 6. 数据契约

### `doc.md`

1. 唯一一级标题，且与 `doc.meta.json` 的 `title` 一致。
2. 章节用 `##` / `###`，不跳级，便于脚本计算 `sections` 行号区间。
3. 图片放同级 `assets/`，用相对路径引用，并在图下补一段可检索的文字说明。
4. 所有代码块标注语言。
5. 日志/配置类文档落盘前必须脱敏，敏感值替换为 `<REDACTED:TYPE>`。

### `doc.meta.json`

按字段分层授权，**`curated` 区只能人工改，任何自动流程都不会覆盖**：

- 标识与分类：`doc_id`、`title`、`category`、`scenario`
- 机生语义：`summary`、`tag_type`、`llm_tags`、`llm_tag_details`、生效 `tags`（默认标签 + 规则标签 + AST 符号标签 + LLM 标签合并归一）、`entities`、`relations`、`sections`
- 来源溯源：`source.source_id / source_key / source_type`、`source.git.commit_sha`、`content_hash`、`raw_path`（绝对路径）等
- 治理状态：`governance.status / revision / update_state / lock_human_edits`
- 提炼记录：`extraction.last_applied`（`job_id`、`profile_id`、`agent`、`base_fingerprint`、`references[]` 等）
- 人工区：`curated.notes / extra_tags / excluded_tags / reviewer / reviewed_at`

`doc_id` 由 `source_key` 确定性派生（小写 slug + 8 位 sha256 前缀，满足 `^[a-z0-9][a-z0-9-]{2,96}$`）。
源文件改名会生成新的 `doc_id`；需要保留身份时用 `kb-cli update <doc_id> --file <new_file>`。

### `index.sqlite`

派生数据，**不要手改**。包含 `index_meta`（`generation_id` / `rebuild_state`）、`docs_meta`、
`doc_tags`、`symbol_tags`、`doc_entities`、`doc_relations`、`doc_reference_deps`、`code_symbols`、
`code_edges` 九张表。索引中**不保存正文**，这是「缩圈 + 定向 rg」能始终读到最新原文的前提。

已入库 Markdown 正文中的相对链接、同一数据源的根路径链接，以及 `/docs/<doc_id>` 链接，可生成有向 `references` 关联。文档详情、关联图谱和 `kb-cli expand` 都能读取这些边。链接边随正文和目标文档更新，同一类型的手工关联优先。驳回关系默认从 `expand`、`search --related-to`、文档详情与图谱中隐藏；检查时可使用 `expand --include-rejected`、`GET /api/docs/{doc_id}?include_rejected=true` 或 `graph --effective-state rejected`。旧索引升级后如果关系图投影待构建，运行 `kb-cli index` 即可补齐关联。

---

## 7. 本地 Web 管理端

```bash
kb-cli web --open            # 默认 http://127.0.0.1:8765，端口读 kb-cli.yaml

# 让局域网内的远程 Worker 接入：必须带访问令牌
export KB_CLI_WEB_TOKEN="$(openssl rand -hex 16)"
kb-cli web --host 0.0.0.0 --open
kb-cli extract worker --server 192.168.1.10:8765 --token "$KB_CLI_WEB_TOKEN"
```

默认只监听 `127.0.0.1`，回环模式下不校验令牌。绑定非 loopback 地址时**必须**提供令牌
（`--token` 或环境变量 `KB_CLI_WEB_TOKEN`），否则启动直接失败——Web UI 会读写知识库，
`/api/extraction/workers/claim` 还会回传快照并接收候选结果。启用令牌后：

- 除 `/api/health` 外的所有 `/api` 请求都需要 `X-KB-Token: <token>`（或 `Authorization: Bearer <token>`）；
- 服务端返回 `index.html` 时会注入 `window.__KB_TOKEN__`，同源页面自动携带该请求头；
- 远程 Worker / Worker TUI 用同一个 `KB_CLI_WEB_TOKEN` 访问服务端。

| 页面 | 路径 | 用途 |
|---|---|---|
| 文档 | `/catalog` | 分类树 + 视角预设 + 标签分面筛选 + rg 检索，多选后批量发起提炼 |
| 文档详情 | `/docs/:docId` | Markdown 预览 / Monaco 编辑、元数据与人工锁、多来源标签编辑、提炼状态、关联与 CodeGraph |
| 审核与质量 | `/quality` | 校验报错、待复核、待合并（内置 Diff 合并） |
| 数据源 | `/sources` | 数据源列表、同步进度与日志、上传新版本 |
| 处理任务 | `/jobs` | 提炼任务队列、阶段事件、重试/取消 |
| 工作区设置 | `/config` | 表单化编辑三份 YAML，保存前校验并预览 Diff |

前端源码在 `web/`（Vite + Vue 3 + TypeScript + Naive UI + Monaco）。开发模式：

```bash
# 终端 1：后端 API
uv run kb-cli web --port 8765

# 终端 2：Vite 热更新，/api 自动代理到 8765
npm --prefix web ci
npm --prefix web run dev -- --open
```

写接口（保存文档、合并候选、保存配置）都要求 `expected_revision`，磁盘 revision 已变化时返回 `409`。

---

## 8. Agent 集成

### 只读查询技能

`kb-cli init` 会把打包好的技能释放到 `.agents/skills/`，并在 `AGENTS.md` 中维护一个
`<!-- KB-CLI:START -->` … `<!-- KB-CLI:END -->` 区块，告诉工作区里的 Agent：回答架构/代码/排障问题时
必须走只读链路，且禁止读 `kb/sources/archive/` 或调用任何写命令。

```text
kb-analyze  →  kb-browse  →  kb-search / kb-codegraph  →  kb-fetch  →  kb-expand  →  带引用的结论
```

`kb-analyze` 是编排入口：先摸清分类范围，再缩圈检索 / 查代码图谱，然后带 `revision` 拉原文核验，
必要时跨类扩展，最后输出「结论 + 证据片段 + 文件/符号/行号引用 + 缺口说明」。

升级技能：`kb-cli skills update`。

### 本地只读 MCP

从源码安装 MCP 依赖可运行 `uv sync --extra mcp`。使用已发布的软件包时安装 `kb-cli[mcp]`。
将宿主的启动命令设为 `kb-cli --root /absolute/path/to/workspace mcp`。例如，使用 `mcpServers` 配置的宿主可填写：

```json
{
  "mcpServers": {
    "kb-cli": {
      "command": "/absolute/path/to/kb-cli",
      "args": ["--root", "/absolute/path/to/workspace", "mcp"]
    }
  }
}
```

宿主通过 stdio 启动进程。`kb_browse`、`kb_search`、`kb_fetch`、`kb_expand`、`kb_codegraph`、
`kb_tags_list`、`kb_tags_facets`、`kb_source_status` 的参数由 CLI 生成，返回相同的 JSON 信封。
`kb_fetch` 支持用 `revision` 核验搜索命中，零命中时也可查看 `degraded_sources`。
宿主启动环境需要能找到 `rg`。遇到旧索引的 `INDEX_NOT_READY` 时，在工作区运行 `kb-cli index` 后再查询。

### 文档知识提炼

确定性治理入库后，可选地把文档交给 CLI Agent 提炼业务规则、约束、冲突与待确认项。

```yaml
# kb-cli.yaml
extraction:
  max_concurrent_jobs: 1
  profiles:
    project-knowledge:
      agent: acp                 # acp | pi | icode
      model: gpt-6-luna
      skills: [extract-project-knowledge, verify-source-evidence]
      timeout_sec: 1800
      max_attempts: 3
      prompt: ''
      agent_bin: npx -y @agentclientprotocol/codex-acp
```

Agent 可执行命令的解析优先级为 `agent_bin` > 环境变量 > 内置默认值；模型凭据由 Worker 运行环境注入，YAML 中不写明文密钥。

| 环境变量 | 用途 | 默认值 |
|---|---|---|
| `KB_CLI_WEB_TOKEN` | Web 绑定非回环地址时的访问令牌，远程 Worker 用同一值 | 无 |
| `KB_ACP_BIN` | `agent: acp` 的 CLI 启动命令 | `pi-acp` |
| `KB_PI_BIN` | `agent: pi` 的 CLI 启动命令 | `pi` |
| `KB_ICODE_BIN` | `agent: icode` 的 CLI 启动命令 | `icode` |
| `XDG_CACHE_HOME` | 远程 Worker 工作目录根 | `~/.cache` |

`agent: icode` 走 iCode 的无头 CLI 形态（`icode run --json`）。此时 `agent_bin` 填可执行文件路径（留空默认 `icode` 或 `KB_ICODE_BIN`），`agent_profile` 对应 `-a`（留空默认 `Code`），`model` 填 `icode model list` 中的档案 id 或名称（留空则用其当前激活档案）；工作目录固定为任务快照，`.agents/skills/` 由 iCode 自行加载：

```yaml
      agent: icode
      agent_bin: /Users/me/Tools/icode
      agent_profile: Code
      model: "156319b07d50"
```

```bash
kb-cli pipeline run --source docs --with-llm --profile project-knowledge
kb-cli extract worker              # 独立进程消费队列，可长期运行
kb-cli extract worker -w 4         # 在当前终端启动 TUI，动态扩缩 4 个 Worker 子进程
kb-cli extract worker --no-tui     # 单进程常驻（systemd/容器内推荐）
kb-cli extract worker --server 192.168.1.10:8765 --token "$KB_CLI_WEB_TOKEN"   # 接入远程 Web 服务
kb-cli extract list --status pending_merge
kb-cli merge <doc_id> --job <job_id> --accept-proposed
```

Worker 每 15 秒内至少刷新一次心跳（空闲轮询与长分块执行期都会续），Web 端以 45 秒为离线阈值：
超过阈值即显示 `stale`，且 `pipeline run` 不再把分块派发给它。

任务库是 `.kb-cli/jobs.sqlite`，与可重建的 `kb/index/index.sqlite` 分离；
Agent 结果先作为候选保存，通过证据回查与脱敏校验后才渲染进 `doc.md` 末尾的
`<!-- kb-cli:extraction:start/end -->` 章节。任务状态：
`queued` / `running` / `pending_merge` / `succeeded` / `failed` / `cancelled` / `superseded`。

---

## 9. 开发

```bash
uv sync --extra dev
uv run pytest -q                   # 148 个用例（含参数化），覆盖 M0 端到端与 Web API
uv run pytest tests/test_phase4_web_ui.py -q
```

仓库结构：

| 路径 | 内容 |
|---|---|
| `kb_cli/cli.py` | 全部 Typer 命令与统一输出封装 |
| `kb_cli/core/` | 配置、锁、数据库、流水线、检索、提炼队列 |
| `kb_cli/parsers/` | 解析器插件注册表与各语言/文档解析器 |
| `kb_cli/web/` | FastAPI 后端与 SPA 静态资源托管 |
| `web/` | Vue 3 前端源码 |
| `skills/` | `governance/` 内置治理技能；`agent/` 指向打包查询技能；工作区可在 `skills/extraction/` 新增自定义提炼技能 |
| `kb_cli/resources/skills/` | 内置查询和提炼技能的维护源 |
| `kb_cli/resources/` | 随包发布的契约、模板与技能（`init` 从这里复制） |
| `doc/` | 方案设计文档（契约、治理、CLI/Web、技能、提炼） |
| `openspec/` | 变更提案与能力规格 |

更细的架构与约定见 [AGENTS.md](./AGENTS.md) 与 [`doc/00_索引与总览.md`](./doc/00_索引与总览.md)。

---

## 10. 安全与边界

- **默认单机运行**：Web 默认只绑回环地址；绑定非 loopback 地址时必须提供访问令牌，
  `/api`（除 `/api/health`）校验 `X-KB-Token` / Bearer，不面向多用户权限体系。
- **凭据只走环境变量**：`registry.yaml` 中禁止 `password` / `token` 等明文字段，
  Git 凭据用 `auth_env` 指定环境变量名，写入时会被校验拒绝。
- **先脱敏再落盘**：`ingest` 阶段完成确定性脱敏，进入 `kb/`、模型或 Agent 的都是脱敏后的内容。
- **归档不参与检索**：`kb/sources/archive/` 保留未脱敏原件供人工核对，但绝不入 Git、不进索引、不给问答 Agent 读。
- **人工区不可覆盖**：`curated` 与人工锁语义保证机器治理不会抹掉人的修订。

---

## 11. 延伸阅读

| 文档 | 内容 |
|---|---|
| [`doc/00_索引与总览.md`](./doc/00_索引与总览.md) | 文档导航与实施路线 |
| [`doc/01_总体方案设计.md`](./doc/01_总体方案设计.md) | 架构、原则、目录与 Git 管理规范 |
| [`doc/02_核心数据契约与目录规范.md`](./doc/02_核心数据契约与目录规范.md) | `doc.md` / `doc.meta.json` / 索引契约 |
| [`doc/03_数据治理与更新机制设计.md`](./doc/03_数据治理与更新机制设计.md) | 类型、解析路由、增量更新与人工锁 |
| [`doc/04_kb-cli命令行与Web管理端设计.md`](./doc/04_kb-cli命令行与Web管理端设计.md) | 命令、JSON 协议、Web API 与配置中心 |
| [`doc/05_提问分析Agent与Skill规范.md`](./doc/05_提问分析Agent与Skill规范.md) | 只读技能编排与分析纪律 |
| [`doc/06_文档Agent知识提炼与任务队列设计.md`](./doc/06_文档Agent知识提炼与任务队列设计.md) | 提炼 profile、队列语义与发布流程 |
