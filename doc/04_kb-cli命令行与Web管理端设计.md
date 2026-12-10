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
kb-cli [--root <workspace_path>] [--json] [--verbose] [--version]   # 未传 --root 时可读取环境变量 KB_CLI_ROOT
├── install [--agent NAME] [--scope project|global] [--install-cli] [--kb PATH] [--root PATH] [--json]
│                                                             # --kb 显式绑定独立 KB 仓库路径（与宿主工程目录解耦）
├── init [<dir>] [--dir <path>] [--git/--no-git] [--skills/--no-skills] [--skills-dir <rel>]
│                                                             # 在新/空目录初始化独立扁平 KB Git 仓库（docs/、sources/、index/、.kb-cli/）
├── skills update [--skills-dir <rel>]                        # 更新只读查询技能与 AGENTS.md 的 kb-cli 管理区块
├── source
│   ├── list                                                  # 列出 registry.yaml 中所有数据源及双水位同步状态
│   ├── add --id <id> --type git|local_dir|upload             # 注册 Git 仓库、本地文档目录或上传目录
│   │       [--url <url>] [--branch <branch>] [--auth-env <ENV>]
│   │       [--sparse-path <path>]... [--path <dir>]
│   │       [--category <c>] [--scenario <s>] [--owner <o>] [--glob <pattern>]
│   └── status [--source <id>]                                # 查看当前 Commit SHA、待处理/失败队列概况
│
├── sync [--repo <id> | --source <id> | --all]                # Git clone/fetch/diff + 本地目录哈希扫描（写入待处理队列）
│        [--ref <tag|sha>] [--full]                           # --ref 为独立只读快照，不推进默认分支水位
├── ingest [--changed | --all]                                # 按知识类型的格式路由解析与脱敏
│          [--doc <id> | --path <file> [--type <category/scenario>]]
│                                                             # 对直接传入的文件显式指定知识类型
├── update <doc_id> --file <new_file> [--force]               # 显式替换单篇文档新版本（归档旧原件 + 防覆盖）
├── normalize [--changed | --all] [--doc <id>] [--reprocess]  # 以确定性规则规整标准 doc.md
│             [--category <c1,c2>]
├── meta [--changed | --all] [--doc <id>]                     # 抽取/刷新 doc.meta.json（保留 curated）
├── validate [--doc <id>] [--strict]                          # Schema / taxonomy 组合 / 断链 / 脱敏门禁校验
├── index [--doc <id> | --rebuild]                            # 在 SQLite 单事务内刷新元数据/标签/关系/CodeGraph 并导出 catalog.json
├── migrate-relations [--drop-draft]                          # 清理 doc.meta.json relations[] 中的旧 status 字段（可选移除草稿条目）
├── migrate-inline-extractions                                # 清理 v1.1 之前 doc.md 中内联的知识提炼标记块
├── pipeline run [--source <id> | --all] [--full]             # 同步、解析并校验候选，通过后写入知识库、更新索引
│                [--with-llm [--profile <id>]]                 # 入库后自动发起 Agent 知识提炼
├── extract
│   ├── submit <doc_id> [--profile <id>] [--ref <doc_id>]...   # 提交单篇；--ref 可重复传入参考文档
│   │          [--rerun] [--idempotency-key <key>]            # 已提炼文档可显式重跑
│   ├── list [--doc <id>] [--status <status>] [--limit <n>]   # 分页查询队列与历史
│   ├── status <job_id> [--after-event <n>]                   # 查看任务、阶段、尝试与增量事件
│   ├── retry <job_id>                                        # 按原快照重试失败或已取消任务
│   ├── cancel <job_id>                                       # 取消排队、运行或待合并任务
│   └── worker [-w|--workers <n>] [--tui | --no-tui] [--server <host:port>] [--token <token>]
│              [--once] [--max-jobs <n>] [--poll-interval <s>] [--lease-sec <n>] [--pi-bin <path>]
│                                                             # 独立运行工作区队列消费者；--server 接入远程 Web 服务
│
├── merge <doc_id> [--diff | --accept-proposed | --keep-human] # 处置上游候选稿
│                  [--job <job_id> [--reject]] [--expected-revision <n>]
│                                                             # 或合并/驳回指定提炼候选（校验乐观锁）
├── review <doc_id> [--status draft|reviewed|published|deprecated]
│                   [--note "..."] [--owner <name>] [--lock | --unlock]
│
├── browse [--category <c1,c2>] [--scenario <s1,s2>]          # 目录路由（查 index.sqlite 元数据/标签）
│          [--tag-type <tt>] [--tags <t1,t2>] [--tag-mode all|any]
│          [--exclude-tags <t1,t2>] [--preset req|dev|test|ops]
│          [--include-symbols] [--owner <o>] [--status published]
│          [--include-needs-review | --exclude-needs-review]  # 默认读取 kb-cli.yaml 配置（默认 true）
├── search <query> [--category <c1,c2>] [--scenario <s1,s2>]  # 先按分类/标签/实体/关联缩圈，再对候选 doc.md 定向 rg(ripgrep)
│          [--tag-type <tt>] [--tags <t1,t2>] [--tag-mode all|any]
│          [--exclude-tags <t1,t2>] [--preset req|dev|test|ops] [--include-symbols]
│          [--entity <e>] [--related-to <doc_id>]             # 默认只使用未驳回关系缩小邻域
│          [--related-type <type>] [--related-origin <source>] [--relation-direction in|out|both]
│          [--status published] [--top-k 10]
│          [--include-needs-review | --exclude-needs-review]
│          [--regex]                                          # 将 <query> 作为正则表达式传给 rg
├── tags
│   ├── list                                                  # 标签命名空间、受控值、别名与视角预设
│   ├── facets [--category] [--scenario] [--status] [--preset] [--tags] [--tag-mode]
│   │                                                         # 按命名空间统计文档/符号标签分面
│   └── retag [--doc <id>] [--force]                          # 基于规则重算 kb/docs/ 标签
├── ast <symbol_or_query>                                     # 代码类结构化检索（AST 符号定义、调用链、表读写、配置引用）
│             [--mode symbol|callers|callees|refs|tables|config]
│             [--repo <id>] [--lang java|sql|shell|plsql|js_ts|python] [--depth 2]
│             [--include-needs-review | --exclude-needs-review]
├── fetch <doc_id> [--file doc.md|extraction.md|raw]          # 精确按章节或行号拉取最新原文片段（持共享读锁）
│         [--section <anchor> | --lines A-B] [--revision <N>] # 传入 --revision 时校验版本一致，防止并发更新读错行
│         [--with-meta] [--include-needs-review | --exclude-needs-review]
├── expand <doc_id> [--depth 1] [--direction both|out|in]     # 沿未驳回显式 relations 扩展
│          [--include-entity-candidates]
│          [--include-rejected]                               # 显式查看已驳回关系
│          [--include-needs-review | --exclude-needs-review]
├── graph <node_id> [--direction both|out|in] [--type <types>] [--origin <sources>]
│          [--review-state draft|confirmed|rejected] [--effective-state active|rejected|needs_review|any]
│          [--actor <id>] [--since <iso8601>] [--until <iso8601>] [--include-unresolved]
│          [--depth 0..6] [--budget 500]                   # 查询有向边与证据；--depth > 0 时改为有界路径遍历
│
├── mcp                                                      # 使用 --root 绑定工作区，通过 stdio 提供只读查询（可选依赖 `mcp` extra）
└── web [--host <host>] [--port <port>] [--token <token>] [--open]
                                                              # 默认 127.0.0.1；绑定非 loopback 必须带 token
                                                              # token 也可由 KB_CLI_WEB_TOKEN 提供
```

关系来源筛选（`graph --origin`、`search --related-origin`、`GET /api/knowledge/edges?origin=` 与 `GET /api/knowledge/paths?origin=`）使用同一组值：`metadata`、`markdown`、`codegraph`、`extraction`、`metadata_entity`。`editorial` 是 `metadata` 的兼容查询别名；响应统一报告 `metadata`，包括旧索引中仍存有 `editorial` 的投影数据。

关系筛选在各入口的参数名对应如下；名称不同，但筛选同一关系字段，不新增 CLI 别名：

| 入口 | `search` 的关系筛选 | 图查询的关系筛选 |
|---|---|---|
| CLI | `--related-type`、`--related-origin`、`--relation-direction` | `--type`、`--origin`、`--direction` |
| MCP | `kb_search`: `related_types`、`related_origins`、`relation_direction` | `kb_graph`: `edge_types`、`origins`、`direction` |
| Web | `GET /api/search`: `relation_type`、`relation_origin`、`relation_direction` | `GET /api/knowledge/edges` / `paths`: `predicate`、`origin`、`direction` |

### 2.1 工作区配置（`kb-cli.yaml`）

```yaml
version: "1.1"
web:
  port: 8765
  max_upload_mb: 20                   # 单文件上传上限（MB），默认 20
pipeline:
  chunk_size: 50                      # 每个分块的文件数；待处理文件超过它或存在在线 Worker 时走分块并行
  chunk_timeout_sec: 1800             # 分块等待的「无进展」超时，超时返回 SYNC_CHUNK_TIMEOUT
search:
  include_needs_review: true          # 默认可检索待审核知识；设为 false 则检索默认排除 needs_review
  default_tag_mode: all               # --tags 多标签默认组合方式：all|any
graph:
  allow_draft_unlock: true             # 是否允许把关系标记为已审阅，不影响草稿关系的查询与遍历
extraction:
  max_concurrent_jobs: 1              # 工作区提炼并发上限
  profiles:
    project-knowledge:
      agent: acp                      # acp（默认）| pi | icode
      agent_bin: "pi-acp"             # 必填：ACP / Pi CLI / iCode CLI 启动命令；Web 新建/切换类型时自动填入默认值
      agent_profile: ""               # 仅 agent: icode 生效，对应 icode run -a；留空默认 Code
      provider: ""                    # 适配器透传的模型提供方（icode 形态忽略）
      model: "openai/gpt-4o-mini"
      thinking: ""                    # 可选推理强度：off|minimal|low|medium|high|xhigh|max
      system_prompt: ""
      prompt: |                       # 启动提示词（兼容旧键 startup_prompt）
        从输入材料提取可独立引用的业务规则、实现约束和待确认项。
        若资料互相冲突，分别列明出处及其影响。
      tools: ""
      skills:
        - extract-project-knowledge
        - verify-source-evidence
      timeout_sec: 1800
      max_attempts: 3
      max_concurrency: 1
    design-knowledge:
      agent: acp
      model: "openai/gpt-4o-mini"
      prompt: |
        提炼技术决策、组件边界和接口依赖，列出各项决策的适用条件与依据。
      skills:
        - extract-project-knowledge
        - verify-source-evidence
      timeout_sec: 1800
      max_attempts: 3
```

示例中的 Skill ID 对应内置提炼技能。工作区可在 `skills/extraction/<skill_id>/SKILL.md` 自定义技能，同名工作区技能优先。Web 与 YAML 可增删、排序配置中的 Skill 组合。修改 Skill 文件后，下次提交使用更新后的内容指纹。Agent 可选项由服务端注册，模型凭据由 Worker 运行环境提供。

`rules/taxonomy.yaml` 中，需求说明书可绑定 `project-knowledge`，技术方案可绑定 `design-knowledge`（键名为 `extraction_profile`）。用户手动选择的配置以及命令中的 `--profile` 优先于类型绑定。类型配置与格式路由见[数据治理设计](./03_数据治理与更新机制设计.md#2-知识类型与解析器配置)。

提炼命令示例：

```bash
kb-cli pipeline run --source local-product-docs --with-llm
kb-cli extract worker
kb-cli extract submit product-requirement-expense --profile project-knowledge --rerun
kb-cli extract status <job_id> --json
```

整链默认做确定性治理，随后可通过 `extract submit` 手动发起知识提炼。添加 `--with-llm` 会在入库后自动发起这项功能。发起结果逐篇返回 `doc_id`、`job_id`（已受理或有活动任务时）和跳过或失败原因。任务执行状态通过 `extract status` 查询，整链调用同时返回确定性治理结果。

### 2.2 运行环境与凭据

YAML 只保存引用名与相对路径，**不落明文密钥**。运行时通过以下环境变量解析可执行文件与凭据，优先级统一为「CLI 参数 / profile 的 `agent_bin` > 环境变量 > 内置默认值」：

| 环境变量 | 用途 | 默认值 |
|---|---|---|
| `KB_CLI_WEB_TOKEN` | `kb-cli web` 绑定非 loopback 时的访问令牌；远程 Worker（`--server`）用同一令牌访问 `/api`，也用于 `extract worker --token` | 无（不提供则拒绝绑定非回环地址，报 `AUTH_TOKEN_REQUIRED`） |
| `KB_ACP_BIN` | `agent: acp` 的 ACP CLI 启动命令 | `pi-acp` |
| `KB_PI_BIN` | `agent: pi` 的 Pi CLI 启动命令 | `pi` |
| `KB_ICODE_BIN` | `agent: icode` 的 iCode CLI 启动命令 | `icode` |
| `XDG_CACHE_HOME` | 远程 Worker 的工作目录根，实际落到 `<XDG_CACHE_HOME>/kb-cli/remote/<server_url 的 sha256>/kb` | `~/.cache` |

`POST /api/config/extraction/verify`（提炼配置校验）会按同一优先级解析 CLI 命令并探测可用模型；`agent_bin` 填写后即覆盖对应环境变量。模型凭据（如各 CLI Agent 自身的 API Key）由 Worker 进程所在环境注入，不写入工作区 YAML、任务快照或索引。

### 2.3 日志与排障（`--verbose`）

长时间运行的命令（`web`、`mcp`）会把日志写入 `<workspace>/.kb-cli/logs/kb-cli.log`（单文件 1 MB 滚动，保留 3 份），无需任何开关：

- 文件固定记录 `INFO` 及以上，含 uvicorn 自身的 `Started server process` / `Shutting down` / 访问日志、`Web lifespan starting/stopping`、内置 worker 线程异常堆栈与 traceback；即使控制台被关闭或重定向丢失，事后仍能取回。uvicorn 的 `log_config` 被置为 `None`，它的记录因此走同一套 handler，不再只留在终端。
- `-v/--verbose` 可写在子命令前（全局）或 `web` / `mcp` 之后，两者等价：root logger 与控制台 handler 都降到 `DEBUG`，uvicorn 的 `log_level` 提到 `debug`。不带该参数时控制台显示 `INFO` 及以上。
- 启动时会打印一行 `Logs: <path>`，便于远程机器上直接定位文件。

排查「启动即退出」时按顺序看：`Started server process` 之后若紧跟 `Application startup failed.` 则 lifespan 抛错，文件里有 traceback；若先出现 `Web lifespan starting` 再到 `Web lifespan stopping`，说明进程收到了中断信号或控制台被关闭。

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
| **`browse`** | `{ "total": int, "include_needs_review": bool, "tag_mode": "all\|any", "applied_tags": [str], "excluded_tags": [str], "docs": [{ "doc_id", "title", "source_path", "category", "scenario", "summary", "tag_type", "tags", "status", "update_state", "revision", "owner", "updated_at" }] }`，可选 `preset`、`symbols` | `INDEX_NOT_READY`、`INDEX_REBUILDING` |
| **`search`** | `{ "query": str, "mode": "scoped_rg\|regex", "candidate_docs": int, "include_needs_review": bool, "tag_mode": "all\|any", "applied_tags": [str], "excluded_tags": [str], "hits": [{ "doc_id", "title", "source_path", "category", "scenario", "tags", "revision", "content_hash", "status", "update_state", "match_type": "rg\|regex\|git_source\|raw_source", "file", "heading", "anchor", "start_line", "end_line", "matched_lines": [int], "snippet", "score", "relationship_paths"?: [{ "node_ids", "edges" }] }] }`，可选 `preset`、`symbols`；传入关系筛选时每个 hit 可带 `relationship_paths`。CLI 的 `degraded_sources` 在 JSON 外层信封，Web 搜索响应在顶层返回 | `INDEX_NOT_READY`、`INVALID_REGEX`、`INVALID_TAG_MODE`、`UNKNOWN_TAG_PRESET`、`RG_NOT_FOUND`、`RG_EXECUTION_ERROR` |
| **`ast`** | `{ "query": str, "mode": str, "symbols": [{ "symbol_id", "doc_id", "repo_id", "commit_sha", "file_path", "lang", "kind", "qualified_name", "signature", "start_line", "end_line" }], "edges": [{ "source_symbol_id", "edge_type", "target_symbol_id", "target_name", "resolution_status": "resolved\|unresolved", "commit_sha", "file_path", "line_no", "col_no" }] }` | `INDEX_NOT_READY`、`AST_NOT_READY`、`INVALID_MODE` |
| **`fetch`** | `{ "doc_id", "file", "origin", "raw_path", "git", "path", "revision", "content_hash", "status", "update_state", "section", "start_line", "end_line", "content", "meta"?: {...} }` | `DOC_NOT_FOUND`、`REVISION_MISMATCH`（附最新 `current_revision`）、`SECTION_NOT_FOUND` |
| **`expand`** | `{ "doc_id", "explicit_relations": [{ "direction", "relation_type", "relation_status", "relation_origin", "target_doc_id", "title", "category", "status", "update_state", "note", "edge_id", "review_state", "effective_state", "reason?" }], "shared_entity_candidates": [{ "entity", "target_doc_id", "title", "category" }] }`；默认排除已驳回关系，`--include-rejected` 可显式包含 | `DOC_NOT_FOUND`、`INDEX_NOT_READY` |
| **`graph`** | 边模式（`--depth 0`）：`{ "edges": [{ "edge_id", "source_node_id", "predicate", "target_node_id", "resolution_state", "review_state", "effective_state", "origins", "updated_at", "note", "actor", "reason", "evidence": [...] }], "truncated": bool }`（最多 5000 条边）；路径模式（`--depth` ≥ 1）：`{ "paths": [{ "node_ids": [str], "edges": [...] }], "truncated": bool }`（最多 `--budget` 条路径）；两种模式都可选 `unresolved_references`（`--include-unresolved`） | `INDEX_NOT_READY`、`INDEX_REBUILDING`、`GRAPH_PROJECTION_PENDING`、`INVALID_RELATION_DIRECTION`、`INVALID_EFFECTIVE_STATE`、`INVALID_REVIEW_STATE`、`INVALID_TIMESTAMP` |

`graph` 的筛选参数只接受下列取值，CLI、`GET /api/knowledge/edges`、`GET /api/knowledge/paths` 与 MCP 的 `kb_graph` 共用同一套校验：

| 参数 | 合法取值 | 非法取值的错误码 |
|---|---|---|
| `--direction` / `direction` | `out`、`in`、`both`（默认 `both`；路径接口默认 `out`） | `INVALID_RELATION_DIRECTION`（与 `search --relation-direction` 同码） |
| `--effective-state` / `effective_state` | `active`、`rejected`、`needs_review`、`any`（默认 `active`） | `INVALID_EFFECTIVE_STATE` |
| `--review-state` / `review_state` | `draft`、`confirmed`、`rejected` | `INVALID_REVIEW_STATE` |
| `--since`、`--until` / `since`、`until` | ISO 8601 时间，如 `2026-01-31`、`2026-01-31T00:00:00Z`、`2026-01-31T08:00:00+08:00`；不带时区的值按 UTC 读取 | `INVALID_TIMESTAMP` |

非法取值返回 exit 1 / HTTP 400，不会以"0 条结果"结束。时间过滤比较的是边的 `updated_at`；`--since` / `--until` 在路径模式下不参与过滤，但非法值同样报错。CodeGraph 证据本身不带时间：仅由 CodeGraph 支持且没有带时间审阅决定的边，其 `updated_at` 为 `null`，因此不会匹配时间范围；其他带时间的证据或审阅决定可为同一条边提供 `updated_at`。

旧版索引迁移后若图投影尚未构建，CLI `graph`、MCP `kb_graph` 和 `GET /api/knowledge/edges` / `paths` 返回 `GRAPH_PROJECTION_PENDING`（Web HTTP 503），提示运行 `kb-cli index`。文档详情和 `GET /api/graph` 在此窗口内从已保存的 `doc_relations` 及审阅决定回退显示关系；`kb-cli expand` 继续读取已保存关系。关系写操作在独占锁内先完成投影再应用修改。已由新版索引生成并标记为 `ready` 的空关系图是有效结果，不会报待构建。

**有界查询与截断**

- `--budget`（1–5000，默认 500）是**返回的路径数上限**。路径按由短到长列出；返回数达到 budget 时 `truncated=true`——此时无法判断是否还有更多路径，调用方加大 budget 确认。`--depth` 是调用方声明的深度上界，单独触达深度不算截断。
- 边模式最多返回 **5000** 条边（与路径 budget 的最大值一致），超出时 `truncated=true`，调用方用 `node_id`、`--direction`、`--type`、`--origin` 缩小范围。目前没有分页参数。
- 查询代价随起点邻域（起点、深度、关系类型、方向）增长，不随全图规模增长：路径查询按层只加载可达的边，证据只为返回的路径和边加载。边数再多也不会报错。
- 三个入口（CLI、`GET /api/knowledge/paths` / `GET /api/knowledge/edges`、MCP `kb_graph`）返回同样的 `paths` / `edges` 与 `truncated`；Web 响应另有 `degraded_sources`、`warnings`（edges 还有 `node_version`、`allow_draft_unlock`、每条边的 `source_revision`）。

`search` 的 `match_type` 有四种：对 `doc.md` 的普通 `rg` 关键词命中、`--regex` 模式的 `regex`，以及回退到原始来源文件检索时的 `git_source`（Git 仓库文件）/ `raw_source`（本地原始件），后者同时给出 `file` 与 `anchor: "#source"`。`browse --include-symbols` 与 `search --include-symbols` 返回的 `symbols[]` 元素为 `{ "symbol_id", "doc_id", "repo_id", "file_path", "lang", "kind", "name", "qualified_name", "start_line", "end_line", "tags": [str] }`（上限 500 条）。`tags list` / `tags facets` 的返回结构、标签命名空间与视角预设契约见[标签体系](./03_数据治理与更新机制设计.md#5-命名空间标签体系)。

> **可见性口径统一**：`browse`、`search`、`fetch`、`expand`、`ast` 统一遵循 `kb-cli.yaml` 中的 `search.include_needs_review` 配置（默认 `true`，设为 `false` 时所有只读接口一致过滤待审核文档，除非显式传入 `--include-needs-review`）。知识边新建时审核状态为 `draft`，解析有效的草稿边仍参与默认查询、路径遍历和关系限定搜索。`graph.allow_draft_unlock`（默认 `true`）只控制是否允许把边标记为已审阅；关闭后关系仍可见可用。

`browse` 和 `search` 默认查找草稿、已审核和已发布文档。需要限定状态时显式指定 `--status`，例如 `--status published`。旧配置中的 `search.default_status` 不参与筛选。文档的审核状态和本次更新是否待复核分别通过 `status` 和 `update_state` 返回。

### 3.2 标准退出码

| 退出码 | 含义 | 典型用途 |
|---|---|---|
| `0` | 成功 | 正常完成 |
| `1` | 参数错误或运行时异常 | 缺配置、Git 认证失败、文件不存在 |
| `2` | 质量门禁未通过（`kb-cli validate`） | 接入 Git CI 阻塞不合规 PR 合入；亦用于拒绝无令牌绑定非回环地址（`AUTH_TOKEN_REQUIRED`） |
| `3` | 存在人工锁冲突（`pending_merge`） | 提醒人工执行 `kb-cli merge` 或在 `kb-cli web` 处理 Diff |

### 3.3 错误码清单

`KBError.code`（CLI JSON 信封的 `errors[].code`）与 Web 的 `detail.code` 是 Agent 分支判断与前端提示的依据，**不是自由文本**。CLI 侧由 `KBError(code=..., exit_code=...)` 抛出；Web 侧由 `app.py` 的 `KBError` 异常处理器转成 `{"detail": {"code", "message", ...}}`，状态码按 `code` 含 `NOT_FOUND` → 404、含 `CONFLICT` → 409、其余 → 400（鉴权失败为 401 `UNAUTHORIZED`）。下表按域列出当前实现中的全部错误码；新增写路径必须从本表选语义相符的码或先扩充契约。

| 域 | 错误码 |
|---|---|
| 工作区、配置与鉴权 | `WORKSPACE_NOT_INITIALIZED`、`INVALID_CONFIG`、`CONFIG_NOT_FOUND`、`CONFIG_VALIDATION_FAILED`、`CONFIG_REVISION_CONFLICT`、`AUTH_TOKEN_REQUIRED`、`UNAUTHORIZED`、`NOT_FOUND`、`INVALID_ARGUMENTS`、`MISSING_ARGUMENT`、`RUNTIME_ERROR`、`MCP_NOT_INSTALLED`、`QUERY_EXECUTION_ERROR` |
| 数据源与同步 | `INVALID_REGISTRY`、`INVALID_SOURCE_TYPE`、`INVALID_GIT_REPO`、`GIT_NOT_FOUND`、`GIT_COMMAND_FAILED`、`LOCAL_DIR_NOT_FOUND`、`PLAINTEXT_SECRET_FORBIDDEN`、`SOURCE_NOT_FOUND`、`SOURCE_ALREADY_EXISTS`、`SOURCE_KEY_CONFLICT`、`SYNC_CHUNK_FAILED`、`SYNC_CHUNK_TIMEOUT`、`SYNC_CHUNK_WORKERS_GONE`、`SYNC_JOB_NOT_FOUND` |
| 解析、入库与人工锁 | `UNSUPPORTED_FORMAT`、`INVALID_TAXONOMY_TYPE`、`INVALID_PARSED_UNITS`、`PARSER_NOT_FOUND`、`FILE_NOT_FOUND`、`INGEST_FAILED`、`HUMAN_LOCK_CONFLICT`、`NO_PROPOSED_CHANGES`、`INVALID_STATUS`、`INVALID_TAG` |
| 校验、脱敏与上传 | `VALIDATION_FAILED`、`UNREDACTED_SECRET`、`REDACTION_LEAK`、`PATH_TRAVERSAL`、`INVALID_FILENAME`、`FILE_TOO_LARGE`、`ASSET_NOT_FOUND` |
| 索引、检索与 AST | `INDEX_NOT_READY`、`INDEX_REBUILDING`、`INDEX_REFRESH_PENDING`、`INVALID_REGEX`、`RG_NOT_FOUND`、`RG_EXECUTION_ERROR`、`INVALID_LINES`、`INVALID_FILE`、`SECTION_NOT_FOUND`、`DOC_NOT_FOUND`、`TARGET_DOC_NOT_FOUND`、`REVISION_MISMATCH`、`REVISION_CONFLICT`、`REVISION_REQUIRED`、`EDGE_REVIEWS_CORRUPT`、`INVALID_MODE`、`AST_NOT_READY`、`INVALID_SCOPE`、`INVALID_RELATION`、`INVALID_RELATION_TYPE`、`INVALID_RELATION_DIRECTION`、`INVALID_EFFECTIVE_STATE`、`INVALID_REVIEW_STATE`、`INVALID_TIMESTAMP`、`INVALID_TAG_MODE`、`UNKNOWN_TAG_PRESET` |
| 提炼配置、Skill 与定价 | `PROFILE_NOT_FOUND`、`SKILL_NOT_FOUND`、`INVALID_SKILL_ID`、`SKILL_READONLY`、`SKILL_IN_USE`、`INVALID_MODEL_PRICING`、`MODELS_DEV_FETCH_FAILED`、`MODELS_DEV_SYNC_FAILED` |
| 任务队列与 Worker | `JOB_NOT_FOUND`、`JOB_ALREADY_ACTIVE`、`JOB_ALREADY_TERMINAL`、`JOB_NOT_PENDING_MERGE`、`JOB_NOT_RETRYABLE`、`JOB_PUBLISH_CONFLICT`、`JOB_DOC_MISMATCH`、`INVALID_JOB_STATE`、`IDEMPOTENCY_CONFLICT`、`CLAIM_PREPARE_ERROR`、`LEASE_EXPIRED`、`LEASE_LOST`、`WORKER_ERROR`、`INVALID_SERVER_URL`、`SNAPSHOT_NOT_FOUND`、`SNAPSHOT_TOO_LARGE` |
| 候选校验与发布 | `CANDIDATE_NOT_FOUND`、`EXTRACTMENT_VALIDATION_FAILED`、`UPSTREAM_PROPOSED_PENDING`、`REFERENCE_VERSION_CONFLICT`、`REF_DOC_NOT_FOUND`、`VERSION_CONFLICT` |

两个例外不在上面的通用映射里：`EDGE_REVIEWS_CORRUPT` 返回 `409`（评审决定文件损坏与本次写入冲突，`detail` 带 `path` 与 `backup_path`），`REVISION_REQUIRED` 返回 `422`（与其它必填参数缺失一致）。

`degraded_sources` 与 `errors[].code` 是两套互补信号：前者说明「查询范围内有数据源损坏」，后者说明「本次调用因何失败」。只读查询应同时检查两者，避免把「数据源坏了」误判成「知识库没有匹配」。

---

## 4. 本地 Web 管理端设计（`kb-cli web`）

离线可执行文件和 wheel 都内置前端，运行 `kb-cli web --open` 启动管理端。FastAPI 同时提供 API 和前端页面。页面从本地 SQLite 任务库与工作区文件读取状态，由独立 Worker 执行提炼。

> **单机安全与并发约束**：
> - **默认回环、可选令牌鉴权**：默认绑定 `127.0.0.1` 且不启用鉴权，适用于单机单用户本地使用。需要让局域网内的远程 Worker 接入时，显式绑定非回环地址（如 `0.0.0.0`）并提供 `--token` 或 `KB_CLI_WEB_TOKEN`，否则启动直接失败（`AUTH_TOKEN_REQUIRED`）。启用令牌后，除 `/api/health` 外的所有 `/api` 请求必须携带 `X-KB-Token`（或 `Authorization: Bearer`）；SPA 页面会注入 `window.__KB_TOKEN__` 供同源请求使用。仍不提供多用户、角色与权限体系。
> - **乐观锁防覆盖**：`PUT /api/docs/{doc_id}` 与 `POST /api/docs/{doc_id}/merge` 必须携带 `expected_revision`；正式正文修改以及 `.proposed` 候选稿的生成/替换/清除均会递增 `revision`，若磁盘上的 `revision` 已变更则返回 `409 Conflict`，防止旧浏览器标签页覆盖新修改或误合并已被替换的候选稿。
> - **无变化保存**：`PUT /api/docs/{doc_id}` 原样保存且没有字段变化时返回 `changed: false`，保留原正文、元数据字节、`revision` 与索引代际；此路径不会仅为比较而创建空的 `curated` 或 `governance` 对象。实际字段写入或状态推进仍按现有规则递增版本，审核状态推进到 `reviewed` / `published` 时仍记录 `curated.reviewed_at`。
> - **状态与文件并发**：队列状态通过短 SQLite 事务提交。配置保存、文档发布与合并使用工作区锁（`.kb-cli.lock`），Agent 执行期间可继续编辑、上传和查看其他文档。
> - **上传、编辑与渲染安全**：`POST /api/docs/{doc_id}/upload` 校验文件名防路径穿越，并按 `web.max_upload_mb`（默认 20 MB）限制单文件体积；Web 手工编辑与合并保存落盘前同样执行 `validate` 脱敏漏检；前端 Markdown 渲染禁用原始 `<script>`/内联事件（`DOMPurify` 清洗），Mermaid 启用 `securityLevel: 'strict'`。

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

- **构建与核心框架**：`Vite 6` + `Vue 3`（`<script setup>` + TypeScript）+ `vue-router`（History 模式，配合 FastAPI SPA fallback）+ `pinia`（全局工作区状态、当前 `config_revision`、Worker 心跳与轮询管理）。
- **UI 组件库**：`Naive UI`（`NConfigProvider`、`NLayout`、`NLayoutSider`、`NMenu`、`NTree`、`NDataTable`、`NForm`、`NTabs`、`NSplit`、`NDrawer`、`NModal`、`NTag`、`NMessage`）。
- **代码/文本与 Diff 编辑器**：`Monaco Editor`（通过 `monaco-editor` 按需加载，Worker 装配在 `web/src/monaco.ts`）：
  - **Markdown / YAML 源码编辑**：使用 `MonacoEditor`（`markdown` / `yaml` 语法高亮、行号、搜索替换）。
  - **冲突合并与变更预览**：使用 `MonacoDiffEditor`（左右双栏只读/可编辑 Diff，用于 `.proposed` 人工锁合并、Agent `job_id` 候选合并，以及配置中心保存前的 YAML 变更预览）。
- **Markdown 渲染与图表**：`markdown-it` + `highlight.js`（代码高亮）+ `DOMPurify`（HTML XSS 清洗）+ `mermaid`（`securityLevel: 'strict'`）。

### 4.2 页面导航、路由与核心交互设计

整体采用 Naive UI `NLayout` 经典后台布局：**左侧可折叠主导航（`NMenu`）+ 顶部状态栏（工作区路径、Worker 在线心跳指示灯、全局搜索快捷键）+ 主内容区**。

| 路由 | 页面名称 | 核心 Naive UI / Monaco 组件 | 关键交互流程 |
|---|---|---|---|
| `/sources` | **数据源与同步面板** | `NTabs`（来源列表 / 来源配置）+ `NDataTable` + `NDrawer`（上传结果/变更清单） | 展示 `kb/sources/registry.yaml` 数据源、`commit_sha`、上次同步时间与 `degraded_sources`；点击“拉取并增量治理”调用 `POST /api/sources/{id}/sync/jobs`（异步受理）并跳转 `/jobs?tab=sync&source_id=...`；支持按数据源上传文件（`POST /api/sources/{id}/upload`）并在抽屉展示已入库/待合并/不支持数量；来源配置直接编辑 `registry.yaml`，或跳转 `/config?tab=taxonomy` 绑定类型。 |
| `/catalog` | **知识目录与检索工作台** | `NSplit`（左 `NTree` 动态分类树 + 右 `NDataTable`）+ 顶部筛选栏 | 按 `taxonomy.yaml` 渲染动态分类树；顶部支持预设视角（`preset`）、标签组合模式（`tag_mode`）、`category`/`scenario`、`owner`、`status`、`llm_processing_state`、`tags`/`exclude_tags`、`source_id` 组合筛选与 `rg` 即时搜索（`/api/search` 命中行号高亮）；支持多选文档后弹窗选择“按类型默认绑定”或“显式指定 Profile”批量提交 `POST /api/extraction/jobs`，逐篇返回 `queued`/`already_active`/`already_current`/冲突提示。 |
| `/docs/:docId` | **双栏预览与在线维护** | `NSplit`（左预览/Monaco + 右 `NTabs` 元数据/标签/知识提炼/关联） | **左栏**：默认展示 `DOMPurify` 清洗后的 `doc.md` + Mermaid + `./assets/` 图片，可切换“提炼全文”（`extraction.md`）与原始来源；点击“编辑源码”切换为 `MonacoEditor`，保存携带 `expected_revision`（`409` 时弹窗提供刷新对照或另存草稿）。<br>**右栏 Tab 1（元数据与版本）**：`NForm` 编辑标题、分类、`owner`、`status`、`lock_human_edits`、`curated.notes`；“上传新版本”通过 `NUpload` 调 `POST /api/docs/{doc_id}/upload`。<br>**右栏 Tab 2（标签）**：展示规则标签、AST 符号标签、LLM 标签、生效标签与符号级标签，可维护 `curated.extra_tags` / `curated.excluded_tags`。<br>**右栏 Tab 3（知识提炼）**：展示 `llm_processing_state`、`last_applied` 与最近任务进展，支持选择 Profile 发起/重跑或一键跳转 Diff 合并。<br>**右栏 Tab 4（跨类关联 & CodeGraph）**：展示默认不含已驳回关系的 Outgoing/Incoming 关联，可通过“显示已驳回”开关查看决定及原因；支持维护显式关联；代码类文档内嵌 `GET /api/docs/{doc_id}/ast` 调用链/表读写/配置引用列表；可一键跳转全局图谱并聚焦当前文档。 |
| `/graph` | **关联与图谱** | Canvas 力导向图 + 图例/关系类型过滤 + 右侧详情面板 | 默认不绘制已驳回关系，右侧关联证据面板也隐藏已驳回边并保留待审证据。右侧详情展示当前节点的关系、证据定位和已知审阅状态/操作者/时间/原因；不提供历史发布对照。支持“全部 / 文档关联 / 代码图谱”三种范围、标题/符号/路径搜索、分类/场景/标签/符号类型/仓库/语言过滤、节点数上限与关系类型开关。 |
| `/quality` | **质量与更新待办看板** | `NTabs`（待合并 / 待复核 / 校验报错 / 已废弃）+ `NModal`（`MonacoDiffEditor`） | 集中展示 `GET /api/reports/validation` 与待处理条目；支持单篇重跑治理（`POST /api/governance/run`）。点击 `pending_merge` 弹出全屏 `NModal` 嵌入 `MonacoDiffEditor`：左栏为当前线上 `doc.md`（若同时存在上游 `.proposed` 与 Agent `job_id` 候选，优先引导先合并上游 `.proposed`），右栏为候选稿，支持“采纳候选 / 保留人工 / 手工编辑合并结果”提交 `POST /api/docs/{doc_id}/merge`（校验 `expected_revision`）。 |
| `/jobs` | **同步与提炼任务队列** | `NTabs`（同步 / 知识提炼 / Worker 集群）+ `NDataTable` + `NDrawer`（任务详情与阶段事件流） | 同步页轮询 `GET /api/sources/sync/jobs`，提炼页按 `doc_id` 与 `status` 筛选并轮询 `GET /api/extraction/jobs`，Worker 页展示心跳、分组与并发；点击任务打开 `NDrawer` 通过 `after_event` 游标增量拉取阶段事件与失败堆栈，支持“重试”（`retry`）、“取消”（`cancel`）与跳转 `/docs/:docId`。 |
| `/config` | **工作区配置中心** | `NTabs`（分类与解析 / 提炼配置 / 检索与 Web / 提炼 Skills / 模型定价）+ `NModal`（`MonacoDiffEditor` YAML 预览） | 表单映射 `kb-cli.yaml`（`config_id=workspace`）与 `rules/taxonomy.yaml`（`config_id=taxonomy`）；数据源配置在 `/sources?tab=registry` 编辑。每页显示文件路径与当前 `config_revision`；提炼启动提示词与高级 YAML 预览使用 `MonacoEditor` / `MonacoDiffEditor`。点击保存前先调 `POST /api/config/{config_id}/validate` 预览 YAML Diff 与生效范围，确认后调 `PATCH /api/config/{config_id}` 写盘；若 `409` 冲突则保留表单草稿并提示刷新对比。 |

### 4.3 本地 HTTP API 契约

| Method & Path | 职责 | 底层复用 |
|---|---|---|
| `GET /api/health` | 健康检查；返回工作区路径、最近 Worker 心跳与分组摘要（唯一免令牌的 `/api` 路由） | 任务库 |
| `GET /api/sources` | 获取数据源列表与同步状态 | `kb_cli.core.pipeline.sources` |
| `POST /api/sources/{id}/sync` | 同步执行指定数据源拉取/扫描与增量治理 | `kb_cli.core.pipeline` |
| `POST /api/sources/{id}/sync/jobs` | 异步受理同步任务（`202`），支持 `?full=true` | `kb_cli.web.sync_jobs` |
| `GET /api/sources/sync/jobs` | 列出同步任务（可按 `source_id`/状态过滤） | `kb_cli.web.sync_jobs` |
| `GET /api/sources/sync/jobs/{job_id}` | 查看同步任务进度、统计与错误 | `kb_cli.web.sync_jobs` |
| `POST /api/sources/{id}/upload` | 向数据源上传一批文件并触发治理 | `kb_cli.core.update` + 同步 |
| `GET /api/catalog` | 获取筛选后的目录清单及工作区分类树，支持 `preset`、`llm_processing_state`、分页 | 索引与类型配置 |
| `GET /api/search` | 分类/标签/实体缩圈 + 定向 `rg` 正文检索 | `kb_cli.core.search` |
| `GET /api/knowledge/edges` | 按端点、方向、类型、证据来源、审核/生效状态、操作者或时间过滤关系；返回证据定位。参数：`node_id`、`direction`（`out`、`in`、`both`）、`predicate`、`origin`、`actor_id`、`since` / `until`（ISO 8601）、`review_state`（`draft`、`confirmed`、`rejected`）、`effective_state`（`active`、`rejected`、`needs_review`、`any`）、`include_unresolved`；非法取值返回 `400`；待建投影返回 `503 GRAPH_PROJECTION_PENDING` 并提示运行 `kb-cli index`。每条边带 `source_revision`（源文档当前的 `governance.revision`；源节点不是文档时为 `null`），供只加载了目标节点的客户端提交 `POST /api/knowledge/edges` | `knowledge_graph.query_edges` |
| `GET /api/knowledge/paths` | 从 `start_node_id` 出发做有界路径遍历，返回路径、证据与截断状态。参数：`predicate`、`origin`、`direction`（`out`、`in`、`both`）、`max_depth`、`budget`；非法 `direction` 返回 `400`；待建投影返回 `503 GRAPH_PROJECTION_PENDING` 并提示运行 `kb-cli index` | `knowledge_graph.query_paths` |
| `POST /api/knowledge/edges` | 按 `expected_revision` 新增草稿关系，或把任意来源的边标记为已审阅、驳回或撤回人工贡献；当前决定写入 `kb/edge-reviews.json`，包含操作者、时间和可选原因，不保留审计事件历史。**源节点是文档的边**（含文档到实体）必须带 `expected_revision`：在独占锁内与**源文档**的 `governance.revision` 比对，缺少返回 `422 REVISION_REQUIRED`，不一致返回 `409 REVISION_MISMATCH`（带 `current_revision`）且不写入任何内容。**源节点不是文档的边**（如符号到符号的 `calls`）没有文档版本可比，不传、不校验。成功返回 `{ ok, edge_id, revision }`，`revision` 为写入后源文档的版本（元数据未变时是当前值，非文档源为 `null`）。`add` / `confirm` / `reject` 在评审决定文件不可读时返回 `409 EDGE_REVIEWS_CORRUPT`，同样不写入任何内容；索引库不存在时返回 `400 INDEX_NOT_READY` | 关系查询投影与当前决定文件 |

该写接口在独占工作区锁内按顺序写入，不是跨文件事务：需要改变关系时先原子写源文档 `doc.meta.json` 并递增 `governance.revision`，然后为 `confirm` / `reject` 保存当前审阅决定，或在 `add` 时清除旧决定，最后调用 `run_index` 刷新派生 SQLite 投影。操作失败时，已完成的文件写入不会自动回滚。若响应报错，先读取文档当前 revision 和关系审阅状态，再运行 `kb-cli index` 重建投影；只有确认决定文件未保存时，才按最新 revision 重试审阅操作，避免重复提交旧 revision。
| `GET /api/tags/facets` | 按命名空间统计文档/符号标签分面 | `kb_cli.core.tags` |
| `GET /api/docs/{doc_id}` | 获取 `doc.md`、`extraction.md`、元数据、上游候选稿、双向关联、`llm_processing_state` 与最近提炼任务摘要；`include_rejected=true` 时包含已驳回关联及 `reason` | 文档存储与任务查询 |
| `PUT /api/docs/{doc_id}` | 保存正文/元数据编辑（校验 `expected_revision` 防覆盖）并自动事务刷新索引 | 文档存储 + 索引 |
| `POST /api/docs/{doc_id}/upload` | 上传新版本原件（路径/大小校验），归档旧件至本地 `kb/sources/archive/` 并触发单篇增量治理 | `kb_cli.core.update` |
| `POST /api/docs/{doc_id}/merge` | 校验 `expected_revision` 后合并或驳回候选，有 `job_id` 时处理指定 Agent 候选 | 治理合并服务 |
| `GET /api/docs/{doc_id}/raw` | 读取原始来源内容（只读预览） | 源文件 |
| `GET /api/docs/{doc_id}/assets/{asset_path}` | 读取文档同级 `assets/` 资源 | 文档目录 |
| `GET /api/docs/{doc_id}/relations/suggestions` | 基于共享实体/CodeGraph 推荐关联文档 | 索引 |
| `POST /api/docs/{doc_id}/relations` | 兼容接口：用 `target_doc_id`、`relation_type`、可选 `note` 和必填 `expected_revision` 新增草稿关联或更新备注；不支持 `status`，新关系保持 `draft`，审阅走 `POST /api/knowledge/edges` | 文档元数据 + 索引 |
| `DELETE /api/docs/{doc_id}/relations` | 删除显式关联边；必须传 `target_doc_id` 与 `expected_revision`，可选 `relation_type` | 文档元数据 + 索引 |
| `GET /api/docs/{doc_id}/ast` | 获取单篇代码文档的符号、出边与入边 | `kb_cli.core.search.code_ast` |
| `GET /api/ast` | 查询代码符号定义、调用链与表/配置引用图 | `kb_cli.core.search.code_ast` |
| `GET /api/graph` | 聚合文档关联与代码符号关系，返回节点/边元组字典压缩载荷、统计与筛选项（`scope`、`q`、`category`、`scenario`、`tags`、`relation_types`、`edge_types`、`symbol_kinds`、`repo_id`、`lang`、`limit`，其中 `limit` 默认 1,000、正值上限 10,000、`0` 表示不限制）；默认省略已驳回关系。图谱和文档详情的关联均包含 `origin` 与 `readonly`，供界面显示来源和决定可用操作；投影待构建时从 `doc_relations` 与审阅决定回退显示关联。详见[关联图渲染实现](./关联图渲染实现.md)。 | `doc_relations` + `code_symbols`/`code_edges` |
| `GET /api/reports/validation` | 获取最新质量校验与更新待办清单 | `kb_cli.core.pipeline.validate` |
| `POST /api/governance/run` | 对单篇文档、数据源或目录重跑指定治理阶段（`all\|validate\|index`） | `kb_cli.core.pipeline` |
| `GET /api/config/{config_id}` | 从磁盘读取实际配置及 `config_revision`，返回表单所需的关联选项；`config_id` ∈ `workspace\|sources\|taxonomy` | 工作区配置加载器 |
| `POST /api/config/{config_id}/validate` | 校验表单草稿，返回字段错误、YAML 变更预览与生效范围 | 工作区配置校验器 |
| `PATCH /api/config/{config_id}` | 按文件版本校验修改、写回本地 YAML 并读回确认 | 工作区配置写入器 |
| `POST /api/config/extraction/verify` | 校验未保存的提炼 profile 草稿：字段、Skill 引用、Agent CLI 可执行探测与可用模型列表 | 提炼配置校验器 |
| `GET /api/extraction/skills` | 列出内置与工作区提炼 Skill | 技能解析 |
| `PUT /api/extraction/skills/{skill_id}` | 新建或更新工作区提炼 Skill | 技能解析 |
| `DELETE /api/extraction/skills/{skill_id}` | 删除工作区提炼 Skill（内置不可删） | 技能解析 |
| `GET /api/extraction/profiles` | 列出 `kb-cli.yaml` 中的提炼 profile 及可用 Agent | 提炼配置 |
| `POST /api/extraction/jobs` | 提交单篇或多篇文档，受理后返回 `202` 与逐篇结果 | 队列提交服务 |
| `GET /api/extraction/jobs` | 按 `doc_id`、`status` 分页列出任务，附 Worker 心跳摘要 | 队列查询服务 |
| `GET /api/extraction/jobs/{job_id}` | 获取任务详情、候选 Diff、增量阶段事件（`after_event`） | 队列查询服务 |
| `POST /api/extraction/jobs/{job_id}/retry` | 对失败/已取消任务按原快照受理新任务，返回新 `job_id` | 队列提交服务 |
| `POST /api/extraction/jobs/{job_id}/cancel` | 取消排队任务或请求终止正在运行的任务 | 队列控制服务 |
| `GET /api/extraction/workers` | 查看 Worker 心跳、分组与在线状态 | 任务库 |
| `POST /api/extraction/workers/heartbeat` | 远程 Worker 上报心跳 | 任务库 |
| `POST /api/extraction/workers/claim` | 远程 Worker 领取任务（含快照文件） | 队列 + 快照 |
| `POST /api/extraction/jobs/{job_id}/lease` | 远程 Worker 续租 | 队列 |
| `POST /api/extraction/jobs/{job_id}/finish` | 远程 Worker 回报结果并触发发布/待合并 | 队列 + 发布 |
| `GET /api/pricing` | 读取模型定价与用量设置 | 定价服务 |
| `PATCH /api/pricing/settings` | 更新定价设置 | 定价服务 |
| `POST /api/pricing/sync` | 同步模型定价目录 | 定价服务 |
| `GET /api/pricing/catalog` | 查看可用模型与价格目录 | 定价服务 |
| `POST /api/pricing/import` | 导入定价文件 | 定价服务 |
| `POST /api/pricing/models` | 新增/更新模型定价条目 | 定价服务 |
| `DELETE /api/pricing/models` | 删除模型定价条目 | 定价服务 |

> 启用访问令牌后，除 `GET /api/health` 外的所有 `/api` 路由都要求 `X-KB-Token`（或 `Authorization: Bearer`）。远程 Worker 的 `heartbeat` / `claim` / `lease` / `finish` 与 `GET /api/extraction/workers` 使用同一令牌。

> **评审决定文件与损坏处理**：当前决定保存在入 Git 的 `kb/edge-reviews.json`。旧版 `.kb-cli/edge-reviews.json` 在首次索引或关系审阅写入时，于独占工作区锁内原子迁移；若 canonical 与旧文件同时存在，canonical 优先且旧文件不改动。只读索引遇到损坏文件时照常完成，并把已有人工决定按"没有决定"投影（被驳回的边会重新出现），原文件保持不动。告警出现在：`kb-cli index` 与 `kb-cli graph` 信封的 `warnings`、`run_index` 返回值的 `warnings`、`GET /api/graph` / `GET /api/knowledge/edges` / `GET /api/knowledge/paths` 响应的 `warnings`。审阅写入被拒绝（`EDGE_REVIEWS_CORRUPT`），损坏内容备份到 `.kb-cli/edge-reviews.corrupt.json` 供人工修复；修复或移走损坏文件后重新索引即恢复。Token Web 模式记录共享身份 `workspace_shared_principal`，不表示具体用户。

提交请求体包含 `docs: [{doc_id, expected_revision}]`、可选 `profile_id` 与 `reference_doc_ids`，以及 `mode: submit|rerun`。请求使用 `Idempotency-Key` 重放原受理结果。批量结果逐篇返回 `queued`、`already_active`、`already_current` 或错误码，成功受理的文档可独立执行。文档版本冲突单篇返回 `409`，批量在相应条目中标明冲突及当前版本。

### 4.4 本地只读 MCP（`kb-cli mcp`）

`kb-cli install` 可选择工程或用户范围。工程范围释放查询技能到 `.agents/skills/`，将 MCP 绑定工程，并写入所选宿主的工程配置。选择 iCode 会生成可放到用户 profile 目录的配置。用户范围释放技能到 `~/.agents/skills/`，写入宿主的用户配置，MCP 随宿主启动目录选取工作区。非交互调用须显式传入 `--agent`，范围默认为工程。

`kb-cli --root <workspace> mcp` 通过 stdio 启动 MCP 服务，把只读命令 `browse`、`search`、`graph`、`ast`、`fetch`、`expand`、`tags list`、`tags facets`、`source status` 暴露为 `kb_*` 工具。工具名由命令路径拼接（如 `tags facets` → `kb_tags_facets`），参数 schema 从 Typer 命令声明生成，调用时以 `--json` 执行同一 CLI 并返回完整 JSON 信封；工具均标记 `readOnlyHint`。该命令依赖可选依赖 `mcp`（`pip install 'kb-cli[mcp]'` 或 `uv sync --extra mcp`），未安装时返回 `MCP_NOT_INSTALLED`。

### 4.5 模型定价与任务成本用量

模型单价存于 `.kb-cli/model_pricing.json`，属本地运行状态，**不入 Git**（与提炼任务库 `.kb-cli/jobs.sqlite` 同目录）。实现见 `kb_cli/core/pricing.py`，Web 接口前缀 `/api/pricing`（7 个路由见 §4.3），配置中心「模型定价」页对应同一文件。

**状态结构**：

```json
{
  "sync_enabled": false,
  "sync_scope": "common",
  "selected_providers": ["anthropic", "openai", "google", "deepseek", "xai", "mistral", "alibaba", "zhipuai", "moonshotai", "minimax"],
  "last_synced_at": null,
  "models": {
    "gpt-4o-mini": {
      "id": "gpt-4o-mini", "name": "GPT-4o mini", "provider": "openai",
      "input": 0.15, "output": 0.6, "cache_read": 0.075, "cache_write": 0.0,
      "source": "models.dev", "updated_at": "2026-12-05T00:00:00Z"
    }
  }
}
```

`input` / `output` / `cache_read` / `cache_write` 单位统一为 **USD / 1M tokens**（每百万 token 美元）。`source` 为 `models.dev`（同步生成）或 `custom`（手工/导入）。同步默认关闭（`sync_enabled: false`），范围 `sync_scope` 取 `common`（上述 10 家常用 provider）、`all`（全量目录）或 `custom`（仅 `selected_providers`）。目录来自 `https://models.dev/api.json`，进程内缓存 **300 秒**，同步时强制刷新；同一模型 ID 跨 provider 重复时按常用 provider 顺序去重，且 `source: custom` 的条目在同步中**保留不被覆盖**。`GET /api/pricing/catalog` 返回可用 provider 与去重后的模型条目，供 `POST /api/pricing/import` 导入。

**任务用量与成本计算**：Worker 在 Agent 执行阶段汇总 `usage_update` 事件并归一化写入任务的 `usage`，`POST /api/extraction/jobs/{job_id}/finish` 可附带 `model` 与 `usage`。归一化后的字段为：

| 字段 | 含义 |
|---|---|
| `input_tokens`、`output_tokens` | 输入 / 输出 token 数 |
| `cache_read_tokens`、`cache_write_tokens` | 缓存读 / 写 token 数 |
| `total_tokens` | 总量（缺省时为四类之和） |
| `cost` | Agent 自报成本（USD）；支持数值或 `{total\|amount}` 形态 |

`usage` 还兼容适配器原始键名（`input` / `inputTokens` / `prompt_tokens`、`outputTokens` / `completion_tokens`、`cacheRead` / `cachedReadTokens`、`totalTokens` 等）。`model` 归一为 `provider/model` 形式（模型名已含 `/` 时原样保留）。任务详情与列表在读取时用 `calculate_job_cost` 追加两个派生字段：

- `cost`：**USD**，保留 6 位小数；`cost_source` 为 `reported`（Agent 自报 `usage.cost > 0`）或 `pricing`（按价格表折算）；两者都不可用时均为 `null`。
- 计价优先级固定为 **Agent 上报 > 价格表**。价格表折算公式为 `(input_tokens×input + output_tokens×output + cache_read_tokens×cache_read + cache_write_tokens×cache_write) / 1_000_000`；四类 token 全为 0 时不计算。
- `match_model_pricing` 先精确匹配模型 ID，再尝试剥离 `provider/` 前缀，最后做大小写不敏感匹配；匹配不到价格条目时不产生成本。

`cost` / `cost_source` 是查询时派生的展示字段，不写回任务库；任务库持久化的是 `model` 与 `usage_json`。

---

## 5. 配置中心与生效机制

### 5.1 本地 YAML 与可视化表单

工作区的持久化配置以**本地文件为唯一信源**。CLI、Web 和 Worker 通过同一个工作区配置加载器读取文件。`kb-cli init` 把默认值和示例配置写入对应文件，初始化后的操作直接使用这些文件。CLI 参数可覆盖当次操作。模型凭据与 Git 凭据由 Worker / 运行环境注入，YAML 中只保存环境变量名或凭据引用，不落明文。任务库记录任务及其执行快照。

| 配置文件 | Web 配置分组 | 可视化编辑 |
|---|---|---|
| `kb/sources/registry.yaml` | 数据源（`/sources?tab=registry`） | 新建、编辑、删除 Git、本地目录与上传数据源。编辑仓库地址、分支、凭据引用、稀疏目录、本地路径和路径映射。通过类型选择器绑定分类，支持输入示例路径预览匹配结果。 |
| `rules/taxonomy.yaml` | 分类与解析 | 在分类树中管理类别、类型和显示名称。按文件格式编辑解析器路由，选择模板和 `extraction_profile`，配置 CodeGraph、脱敏及来源类型。可编辑文件名版本归一规则和冲突策略。 |
| `kb-cli.yaml` | 提炼配置 | 使用 `Monaco Editor` 编辑启动提示词，增删与排序工作区 Skill，选择 Agent（acp / pi / icode）、模型、超时、重试与并发参数。可查看引用该配置的所有知识类型。 |
| `kb-cli.yaml` | 检索与 Web | 表单编辑 Web 默认端口、`search.include_needs_review`、`graph.allow_draft_unlock`、`pipeline.chunk_size`；关闭草稿解锁只禁用“审阅”操作，不改变关系可见性。 |
| `skills/extraction/<skill_id>/SKILL.md` | 提炼 Skills | 新建、编辑、删除工作区提炼 Skill；与内置 Skill 同名时覆盖内置版本。 |
| `.kb-cli/model_pricing.json` | 模型定价 | 同步 models.dev 目录、导入或手工维护模型单价，用于任务成本估算；属本地运行状态，不入 Git。 |

所有可配置字段都提供表单控件。以同一文件为目标的表单分组修改各自的字段，并提供 YAML 变更预览。每页标注所编辑的工作区文件及其版本。目录树、解析器和 Skill 的选择项来自当前 YAML 与工作区已注册能力。选择需要引用另一文件的条目时，界面展示引用对象及其配置入口。配置 API 用 `workspace` 定位 `kb-cli.yaml`，用 `sources` 定位 `kb/sources/registry.yaml`，用 `taxonomy` 定位 `rules/taxonomy.yaml`。

### 5.2 保存与生效

1. **从实际文件打开。** 服务端读取磁盘内容，用文件内容哈希生成 `config_revision`。用户直接编辑 YAML 后，刷新页面即可看到新值。配置文件缺失或内容无效时显示文件名、定位信息与错误原因，受影响的新操作报告配置错误。
2. **校验并写回。** 保存请求包含 `expected_config_revision` 和字段变更。后端在工作区锁内重读 YAML，检查文件版本、字段值和跨文件引用，例如数据源路径映射指向的知识类型、类型指向的提炼配置。校验成功后保留未编辑字段及其注释，原子替换目标 YAML，读回确认并返回写盘后的 `config_revision`。版本冲突返回 `409` 并保留页面草稿以便对照，配置不合法或写盘失败时明确报错。
3. **由实际执行路径应用。** Web 与 CLI 发起新操作时读取已保存的配置版本，Worker 在下一轮领取任务时读取工作区运行参数。保存成功后，分类名称、类型树等界面配置通过重新读取生效。搜索、问答、数据源映射及解析规则分别用于下一次对应操作。启动提示词、Skill 组合和类型绑定用于之后新发起的提炼任务，已经入队的任务按其快照执行。
4. **展示具体影响。** 保存结果显示文件路径、已保存版本和生效时机。数据源或解析规则的更改应用到下一次同步或入库，页面提供同步或重跑入口以处理存量文档。Web 端口在下次启动时读取，页面标明何时启用新端口。

每次保存写回一个配置文件。涉及多个文件的新增或修改时，配置中心可在各步骤间跳转，使用已保存的对象作为引用选项。例如先保存新的提炼配置，再在类型表单中绑定，最后在数据源表单中选择该类型。

### 5.3 验收

| 场景 | 可观察结果 |
|---|---|
| Web 修改数据源映射 | 保存后的 `kb/sources/registry.yaml` 包含新规则。CLI 下一次同步按新规则确定知识类型。 |
| Web 修改解析路由与类型绑定 | `rules/taxonomy.yaml` 包含新值。下一次入库选择新的解析器，新提炼任务采用新绑定。 |
| Web 修改提示词、Skill 或检索 | `kb-cli.yaml` 包含新值。新任务记录新版提炼配置，下一次查询采用更新后的默认检索参数。 |
| 直接编辑 YAML | 已运行的 Web 刷新后显示新值，下一次对应操作使用同一个版本。Web 重启后读取的值一致。 |
| 冲突或写入失败 | 旧版本页面保存时显示冲突。无效引用与文件不可写时页面报告错误，磁盘保持原有配置。 |
