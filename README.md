# kb-cli · KnowOps Lite

**将代码、产品文档、日志与发布记录整理为支持 Git 评审的知识库。**

`kb-cli` 从 Git 仓库、本地目录或上传文件同步内容，经解析、脱敏和校验后生成 Markdown 与元数据，并通过 CLI、本地 Web 管理端、工作区技能及只读 MCP 提供治理与查询能力。

- **Git 管理知识**：正文与元数据保存在 `kb/docs/`，支持 Diff、PR 评审与回滚；索引与任务由本地 SQLite 管理。
- **范围检索原文**：按分类、标签、实体与关联缩圈后调用 ripgrep 检索 Markdown 原文。
- **AST 分析查询**：基于内置源码解析提供符号定位、调用链追踪、表读写与配置引用查询（`kb-cli ast`）。

[安装与升级](#1-安装) · [快速开始](#2-快速开始) · [命令总览](#4-命令总览) · [Web 管理端](#7-本地-web-管理端) · [Agent 集成](#8-agent-集成)

---

## 1. 安装

从 [Latest Release](https://github.com/tautcony/knowops/releases/latest) 下载对应平台的离线包，解压后运行包内的安装脚本。

**macOS / Linux**

```sh
sh ./install.sh
```

**Windows x64 · PowerShell**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

安装脚本把程序放入版本目录。macOS 和 Linux 的默认入口是 `~/.local/bin/kb-cli`，目录设置见 `--help`。

### 查看版本、升级与卸载

安装脚本加 `--check` 查看版本，加 `--uninstall` 卸载。升级前停止 Web、Worker 和 MCP，再运行新版安装脚本。旧版多文件包请先用原脚本卸载。

---

## 2. 快速开始

### 初始化工作区

在目标目录运行 `kb-cli init`。

### 接入数据源

填写实际的数据源标识和目录路径。分类与场景见工作区的 `rules/taxonomy.yaml`。

```bash
kb-cli source add --id SOURCE_ID --type local_dir --path 'SOURCE_PATH' \
  --category CATEGORY --scenario SCENARIO
kb-cli pipeline run --source SOURCE_ID
```

Git 仓库用 `--type git`，并提供 `--url` 和 `--branch`。认证时通过 `--auth-env` 指定凭据环境变量名。上传文件在 Web 管理端的数据源页管理。

### 查询与管理

用 `kb-cli browse` 查看入库文档，用 `kb-cli search QUERY` 搜索，再用 `kb-cli fetch DOC_ID` 读取原文。运行 `kb-cli web --open` 打开管理端。

---

## 3. 治理流水线

`kb-cli pipeline run` 依次执行 `sync → ingest → normalize → meta → validate → index`。各阶段可单独重跑。加 `--with-llm` 会在入库后提交提炼任务。

待处理文件数超过 `pipeline.chunk_size` 或存在在线 Worker 时，流水线按块并行，各块独立校验和提交。同步、校验和合并规则见[数据治理与更新机制](./doc/03_数据治理与更新机制设计.md)。

同步后文档未更新、校验失败、出现待合并版本或索引需要恢复时，见[维护者排障手册](./doc/03_数据治理与更新机制设计.md#7-维护者排障手册)。

---

## 4. 命令总览

| 用途 | 命令 |
|---|---|
| 初始化和技能 | `init`、`skills update` |
| 注册和检查数据源 | `source add`、`source list`、`source status` |
| 治理、审核和合并 | `pipeline run`、`update`、`review`、`merge`、`tags retag` |
| 检索和阅读 | `browse`、`search`、`fetch`、`ast`、`graph`、`expand`、`tags list`、`tags facets` |
| 提炼任务 | `extract submit`、`extract list`、`extract status`、`extract retry`、`extract cancel`、`extract worker` |
| 本地服务 | `web`、`mcp` |

用 `kb-cli <命令> --help` 查看参数，`--json` 获取结构化输出。协议、退出码和 API 见[命令行与 Web 管理端设计](./doc/04_kb-cli命令行与Web管理端设计.md)。

---

## 5. 工作区目录

```text
工作区/
├── kb-cli.yaml                # 工作区配置，入 Git
├── kb/
│   ├── docs/                  # 正文和元数据，入 Git
│   ├── sources/registry.yaml  # 数据源注册表，入 Git
│   ├── edge-reviews.json      # 人工关联审阅决定，入 Git
│   └── index/                 # 可重建索引
├── .kb-cli/                   # 本地任务库、输入快照和候选产物
├── rules/                     # 分类规则与模板，入 Git
└── .agents/skills/            # Agent 查询技能
```

新克隆工作区后运行 `kb-cli index --rebuild` 重建索引。构建 AST 代码索引前先运行 `kb-cli sync` 获取源码。

---

## 6. 数据契约

`doc.md` 保存正文，`doc.meta.json` 保存元数据。索引只保存结构化查询数据，检索命中后读取原文。文件格式、字段和索引结构见[核心数据契约与目录规范](./doc/02_核心数据契约与目录规范.md)。

---

## 7. 本地 Web 管理端

`kb-cli web --open` 默认打开 `http://127.0.0.1:8765`，可管理文档、数据源、审核与提炼任务。

绑定非回环地址时必须设置访问令牌。Web 服务端和远程 Worker 使用同一个 `KB_CLI_WEB_TOKEN`，`SERVER_ADDRESS` 填写 Worker 可访问的服务地址和端口。

```bash
# Web 服务端
kb-cli web --host 0.0.0.0

# Worker 端
kb-cli extract worker --server SERVER_ADDRESS
```

---

## 8. Agent 集成

运行 `kb-cli install`，用方向键和空格选择 Codex、Pi 或 iCode，再选仅当前工程或所有工程。直接从离线包运行时，向导也可放置独立可执行文件。

```bash
kb-cli install --agent codex --agent pi --agent icode
```

脚本可重复传入 `--agent`，用 `--scope global` 配置所有工程。Codex 和 Pi 的工程配置需信任工程后加载，iCode 按提示启用 Agent profile。

用 `kb-cli skills update` 更新查询技能。离线包内置 MCP，Python 包可用 `pip install 'kb-cli[mcp]'` 安装。

### 文档知识提炼

在 `kb-cli.yaml` 配置提炼 profile，填入实际的文档 ID 和 profile 名称。

```bash
kb-cli extract submit DOC_ID --profile PROFILE_ID
kb-cli extract worker
```

模型、适配器配置、任务状态和候选稿处理见[知识提炼与任务队列](./doc/06_文档Agent知识提炼与任务队列设计.md)。

---

## 9. 开发

克隆仓库后安装依赖并运行测试。

```bash
uv sync --extra dev --extra mcp
uv run --extra dev --extra mcp pytest -q
```

### Web 开发

在一个终端运行后端，将 `WORKSPACE` 换成已初始化的工作区路径。

```bash
uv run kb-cli --root WORKSPACE web --port 8765
```

在另一个终端启动 Vite，由它把 `/api` 代理到后端。

```bash
npm --prefix web ci
npm --prefix web run dev -- --open
```

### 构建与发布

在有 Node.js 22、npm 和 uv 的构建机上运行 `uv build`。将 wheel 交给同平台的 Python 3.12 构建机，生成单文件离线包，产物默认写入 `bundles/`。

```bash
uv run --locked --python 3.12 --no-sync python scripts/build_bundle.py --wheel WHEEL_PATH
```

发版时更新 `pyproject.toml` 和 `kb_cli/__init__.py` 的版本，运行 `uv lock`，再推送匹配的 `vX.Y.Z` 标签。CI 构建、验证并发布离线包、wheel 和源码包。

---

## 10. 安全与边界

- 数据源凭据必须通过环境变量提供。
- 正文入库或交给 Agent 前先脱敏。`kb/sources/archive/` 保存原件，隔离于 Git、索引和只读技能。
- `curated` 字段和人工锁保护人工修订。

---

## 11. 延伸阅读

[设计文档索引](./doc/00_索引与总览.md) · [代码地图与开发约定](./AGENTS.md)
