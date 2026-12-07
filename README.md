# kb-cli · KnowOps Lite

**把代码、产品文档、日志和发布记录整理成可用 Git 评审的知识库。**

`kb-cli` 从 Git 仓库、本地目录或上传文件同步内容，经解析、脱敏和校验后生成 Markdown 与元数据。团队可以用 CLI 和本地 Web 管理端治理资料，也可以让 AI Agent 通过工作区技能或只读 MCP 查询并引用原文。

- **用 Git 管理知识。** 正文与元数据保存在 `kb/docs/`，可查看 Diff、发起 PR 评审和回滚。默认使用本地 SQLite 管理索引与任务。
- **按范围搜索原文。** 先用分类、标签、实体和关联缩小范围，再用 ripgrep 搜索 Markdown，适合查短中文词、错误码和配置键。
- **追查代码关系。** CodeGraph 查询支持定位符号、追踪调用、查看表读写和配置引用。

[安装与升级](#1-安装) · [快速开始](#2-快速开始) · [命令总览](#4-命令总览) · [Web 管理端](#7-本地-web-管理端) · [Agent 集成](#8-agent-集成)

---

## 1. 安装

### 准备离线包

在能访问仓库的机器上，从 [GitHub Releases](https://github.com/tautcony/knowops/releases) 下载与**目标机**匹配的离线包，然后复制到目标机并解压。文件名格式为 `kb-cli-VERSION-平台.扩展名`。

| 目标机 | 平台后缀 |
|---|---|
| macOS Apple Silicon | `macos-arm64.tar.gz` |
| macOS Intel | `macos-x64.tar.gz` |
| Linux ARM64（glibc） | `linux-arm64.tar.gz` |
| Linux x86-64（glibc） | `linux-x64.tar.gz` |
| Windows x64 | `windows-x64.zip` |

离线包包含 Python 3.12、运行依赖、ripgrep、MCP 和编译好的 Web UI。目标机解压后即可安装，无需联网或安装 Python、uv、Node.js、GitHub CLI。同步 Git 数据源另需 Git，远程仓库与在线模型仍各自需要网络访问。

### 在目标机安装

进入解压后的包目录。macOS 和 Linux 用 Shell 安装：

```sh
sh ./install.sh
```

Windows x64 用 PowerShell 安装：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

把安装脚本输出的命令目录加入 `PATH`，再运行 `kb-cli --help`。macOS 和 Linux 的命令目录默认为 `~/.local/bin`，Windows 默认为 `%LOCALAPPDATA%\kb-cli`。可用 `KB_CLI_INSTALL_DIR` 指定安装目录。macOS 和 Linux 还可用 `KB_CLI_BIN_DIR` 指定命令目录。升级和卸载时沿用同一设置。

### 查看版本、升级与卸载

检查版本会显示本机已安装的版本和当前离线包的版本。升级或切换到指定版本时，先停止 Web、Worker 和 MCP 进程，然后运行所选离线包中的安装命令。

| 操作 | macOS / Linux | Windows PowerShell |
|---|---|---|
| 查看版本 | `sh ./install.sh --check` | `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Check` |
| 卸载 | `sh ./install.sh --uninstall` | `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall` |

已有工作区可运行 `kb-cli skills update` 刷新查询技能。索引迁移与重建按发布说明执行。卸载移除安装包管理的程序和命令入口，工作区数据留在原目录。

### 从源码运行或构建离线包

在可联网的构建机上克隆仓库。可编辑安装下，`kb-cli web` 提供 API，页面通过 [Vite 开发服务器](#7-本地-web-管理端)访问。

```bash
gh repo clone tautcony/knowops
cd knowops
uv sync --extra dev --extra mcp
uv run kb-cli --help
```

在有 Node.js 22、npm 和 uv 的环境运行 `uv build`，构建含 Web UI 的 wheel。然后在与目标机相同的系统和架构上运行 `uv run --no-sync python scripts/build_bundle.py --wheel WHEEL_PATH`，将 `WHEEL_PATH` 换成已构建的 wheel 路径，产物默认写到 `bundles/`。

---

## 2. 快速开始

### 初始化工作区

进入要用作知识库的目录，运行 `kb-cli init`。这会生成 `kb-cli.yaml`、`rules/`、`.agents/skills/` 和 `AGENTS.md` 中的查询说明。

### 接入数据源

将命令中的 `SOURCE_ID` 和 `SOURCE_PATH` 换成数据源标识与资料目录的路径。分类 `CATEGORY` 和场景 `SCENARIO` 取自工作区的 `rules/taxonomy.yaml`。

```bash
kb-cli source add --id SOURCE_ID --type local_dir --path 'SOURCE_PATH' \
  --category CATEGORY --scenario SCENARIO
kb-cli pipeline run --source SOURCE_ID
```

Git 仓库用 `--type git` 登记，填写实际的 `--url` 和 `--branch`。需认证时，用 `--auth-env` 指定存放凭据的环境变量名。上传文件可在 Web 管理端的数据源页管理。

### 查询与管理

用 `kb-cli browse` 查看入库文档，用 `kb-cli search` 搜索关键词，再用 `kb-cli fetch` 加文档 ID 读取原文。安装了带 Web UI 的 wheel 时，运行 `kb-cli web --open` 打开管理端。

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

安装脚本已包含 MCP 依赖。从源码运行时用 `uv sync --extra mcp` 安装；手动安装 wheel 时在文件路径后加 `[mcp]`。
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
在 Windows 上，使用 Pi 或 iCode 命令行适配器时，`agent_bin` 指定原生可执行文件。Node.js Agent 可用 `node.exe` 加 JavaScript 入口文件。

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
uv run pytest -q
uv run pytest tests/test_phase4_web_ui.py -q
```

发布时更新 `pyproject.toml` 与 `kb_cli/__init__.py` 中的版本号，运行 `uv lock` 更新锁文件，然后为该提交推送匹配的 `vX.Y.Z` 标签。CI 构建并检查各平台的离线包，然后连同 wheel 和源码包发布到 GitHub Releases。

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
