# 04. `kb-cli` 命令行与 `kb-cli web` 本地管理端设计

> 统一可执行命令名固定为 **`kb-cli`**（避免与根目录下的 `kb/` 文件夹冲突）；本地 Web 管理端统一由 **`kb-cli web`** 启动。

---

## 1. `kb-cli` 架构定位

`kb-cli` 是一个标准 Python 包（`pyproject.toml` 注册 `kb-cli = kb_cli.cli:app`），实现**一套核心逻辑、三处复用**：
1. **终端用户**：直接运行 `kb-cli` 完成同步、治理、更新、校验、检索与启动 Web 管理端。
2. **治理与问答 Skills**：各 `SKILL.md` 统一调用 `kb-cli <subcommand> --json`，自身不维护重复脚本。
3. **本地 Web 管理端（`kb-cli web`）**：直接 import `kb_cli.core` 提供 HTTP API，保证 CLI 与 Web 行为完全一致。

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
├── ingest [--changed | --doc <id> | --path <file>]           # 按 6 大类 25 场景解析 + 前置脱敏 + code 类抽取 CodeGraph
├── update <doc_id> --file <new_file> [--force]               # 显式替换单篇文档新版本（归档旧原件 + 防覆盖）
├── normalize [--changed | --doc <id> | --reprocess]          # 规整为标准 doc.md（默认确定性；--with-llm 调 OpenAI 兼容接口）
│             [--category <c1,c2>] [--with-llm]
├── meta [--changed | --doc <id>] [--with-llm]                # 抽取/刷新 doc.meta.json（保留 curated）
├── validate [--doc <id>] [--strict]                          # Schema / taxonomy 组合 / 断链 / 脱敏门禁校验
├── index [--doc <id> | --rebuild]                            # 在 SQLite 单事务内刷新元数据/标签/关系/CodeGraph 并导出 catalog.json
├── pipeline run [--source <id> | --all] [--full]             # 一键串联 sync → ingest → normalize → meta → validate → index
│                [--with-llm]
│
├── merge <doc_id> [--diff | --accept-proposed | --keep-human] # 处理人工锁冲突 (doc.md.proposed + doc.meta.proposed.json)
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
└── web [--port 8765] [--open]                                # 单机本地 Web 管理端（固定仅监听 127.0.0.1）
```

### 2.1 工作区配置（`kb-cli.yaml`）

```yaml
version: "1.1"
search:
  default_status: "published"
  include_needs_review: true          # 默认可检索待审核知识；设为 false 则检索默认排除 needs_review
llm:
  provider: "openai_compatible"
  base_url: "http://127.0.0.1:8000/v1" # 或兼容 OpenAI Completions / Chat Completions 的任意端点
  model: "gpt-4o-mini"
  api_key_env: "KB_LLM_API_KEY"        # 仅从环境变量读取，严禁明文写入
  timeout_sec: 60
```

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

### 3.2 标准退出码

| 退出码 | 含义 | 典型用途 |
|---|---|---|
| `0` | 成功 | 正常完成 |
| `1` | 参数错误或运行时异常 | 缺配置、Git 认证失败、文件不存在 |
| `2` | 质量门禁未通过（`kb-cli validate`） | 接入 Git CI 阻塞不合规 PR 合入 |
| `3` | 存在人工锁冲突（`pending_merge`） | 提醒人工执行 `kb-cli merge` 或在 `kb-cli web` 处理 Diff |

---

## 4. 本地 Web 管理端设计（`kb-cli web`）

单命令启动：`kb-cli web --port 8765 --open`，技术栈为 **Python FastAPI（单进程托管打包后的轻量 SPA 前端）**，零数据库依赖。

> **单机安全与并发约束**：
> - **仅监听回环地址**：固定绑定 `127.0.0.1`，不对外网/局域网暴露。
> - **乐观锁防覆盖**：`PUT /api/docs/{doc_id}` 与 `POST /api/docs/{doc_id}/merge` 必须携带 `expected_revision`；正式正文修改以及 `.proposed` 候选稿的生成/替换/清除均会递增 `revision`，若磁盘上的 `revision` 已变更则返回 `409 Conflict`，防止旧浏览器标签页覆盖新修改或误合并已被替换的候选稿。
> - **写操作串行化**：所有写接口通过工作区文件锁（`.kb-cli.lock`）与终端 CLI 互斥。
> - **上传、编辑与渲染安全**：`POST /api/docs/{doc_id}/upload` 校验文件名防路径穿越并限制单文件体积；Web 手工编辑与合并保存落盘前同样执行 `validate` 脱敏漏检；前端 Markdown 渲染禁用原始 `<script>`/内联事件（HTML sanitize），Mermaid 启用 `securityLevel: 'strict'`。

### 4.1 五大核心页面

1. **数据源与同步面板**
   - 展示 `registry.yaml` 中所有 Git 仓库与本地目录、当前 `commit_sha`、上次同步时间。
   - 一键触发“拉取并增量治理”，实时展示新增/修改/重命名/删除文件清单与运行日志。
2. **知识目录与多维筛选**
   - 左侧按 **6 大类 → 25 场景** 树形导航；顶部支持 `owner`、`status`、`update_state`、`tag_type`、`tags`、`source_id` 组合过滤与即时全文搜索。
3. **双栏预览与在线维护**
   - **左栏**：Markdown 渲染（代码高亮、表格、Mermaid、本地架构图），一键切换源码编辑保存。
   - **右栏**：Metadata 结构化表单，支持改分类/标签/责任人、写 `curated.notes`、切换审核状态、开关 `lock_human_edits`，并支持**点击“上传新版本”直接覆盖更新当前文档**。
4. **跨类关联视图**
   - 展示当前文档的正向依赖（Outgoing）与反向被引用（Incoming），实现“联机接口 ↔ Java/SQL/PKG ↔ 配置文件 ↔ 历史生产问题”一键跳转。
5. **质量与更新待办看板**
   - 集中列出 `validate` 报错、待复核（`needs_review`）、待合并冲突（`pending_merge`，页面内左右 Diff 对比合并）、以及已软删除（`deprecated`）条目，支持单篇一键重跑治理。

### 4.2 本地 HTTP API 契约

| Method & Path | 职责 | 底层复用 |
|---|---|---|
| `GET /api/sources` | 获取数据源列表与同步状态 | `kb_cli.core.sync` |
| `POST /api/sources/{id}/sync` | 触发指定数据源拉取/扫描与增量治理 | `kb_cli.core.pipeline` |
| `GET /api/catalog` | 获取筛选后的目录清单 | `kb_cli.core.index` |
| `GET /api/search` | 分类/标签/实体缩圈 + 定向 `rg` 正文检索 | `kb_cli.core.search` |
| `GET /api/docs/{doc_id}` | 获取 `doc.md`、`doc.meta.json`、`doc.md.proposed`、`doc.meta.proposed.json` 及双向关联 | `kb_cli.core.store` |
| `PUT /api/docs/{doc_id}` | 保存正文/元数据编辑（校验 `expected_revision` 防覆盖）并自动事务刷新索引 | `kb_cli.core.store + index` |
| `POST /api/docs/{doc_id}/upload` | 上传新版本原件（路径/大小校验），归档旧件至本地 `sources/archive/` 并触发单篇增量治理 | `kb_cli.core.update` |
| `POST /api/docs/{doc_id}/merge` | 提交人工锁 Diff 合并结果（校验 `expected_revision`），合并并清理 `.proposed*` | `kb_cli.core.merge` |
| `GET /api/codegraph` | 查询代码符号定义、调用链与表/配置引用图 | `kb_cli.core.codegraph` |
| `GET /api/reports/validation` | 获取最新质量校验与更新待办清单 | `kb_cli.core.validate` |
| `POST /api/governance/run` | 对单篇文档或目录重跑指定治理阶段 | `kb_cli.core.pipeline` |
