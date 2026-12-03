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
├── init [--dir <path>]                                       # 初始化 6 大类 25 场景目录骨架、Schema 与默认配置
├── source
│   ├── list                                                  # 列出 registry.yaml 中所有数据源及同步状态
│   ├── add --id <id> --type git|local_dir ...                # 注册 Git 仓库或本地文档目录
│   └── status [--source <id>]                                # 查看当前 Commit SHA / 文件变更概况
│
├── sync [--repo <id> | --source <id> | --all]                # Git clone/fetch/diff + 本地目录哈希扫描
│        [--ref <tag|sha>] [--full]
├── ingest [--changed | --doc <id> | --path <file>]           # 按 6 大类 25 场景分发解析与脱敏
├── update <doc_id> --file <new_file> [--force]               # 显式替换单篇文档新版本（归档旧原件 + 防覆盖）
├── normalize [--changed | --doc <id> | --reprocess]          # 规整为标准 doc.md
├── meta [--changed | --doc <id>]                             # 抽取/刷新 doc.meta.json（保留 curated）
├── validate [--doc <id>] [--strict]                          # Schema / 词表 / 断链 / 脱敏门禁校验
├── index [--doc <id> | --rebuild]                            # 增量或全量刷新 catalog.json 与 fts.sqlite
├── pipeline run [--source <id> | --all] [--full]             # 一键串联 sync → ingest → normalize → meta → validate → index
│
├── merge <doc_id> [--diff | --accept-proposed | --keep-human] # 处理人工锁冲突 (doc.md.proposed)
├── review <doc_id> [--status draft|reviewed|published|deprecated]
│                   [--note "..."] [--owner <name>] [--lock | --unlock]
│
├── browse [--category <c>] [--scenario <s>]                  # 目录路由（读 catalog.json）
│          [--status published] [--owner <o>] [--tag <t>]
├── search <query> [--category <c1,c2>] [--scenario <s>]      # FTS5 BM25 + 元数据过滤检索（--regex 走 ripgrep）
│          [--tags <t1,t2>] [--status published] [--top-k 10]
├── fetch <doc_id> [--section <anchor> | --lines A-B]         # 精确按章节或行号拉取原文片段
│         [--with-meta]
├── expand <doc_id> [--depth 1] [--direction both|out|in]     # 沿 relations 与共享 entities 跨类扩展
│
└── web [--port 8765] [--host 127.0.0.1] [--open]             # 单命令启动本地 Web 管理端
```

---

## 3. 统一输出协议与退出码

### 3.1 `--json` 结构化响应契约（供 Agent 与自动化消费）

```json
{
  "ok": true,
  "command": "search",
  "data": { "...": "..." },
  "warnings": [],
  "errors": []
}
```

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
| `GET /api/search` | 全文 + 元数据混合检索 | `kb_cli.core.search` |
| `GET /api/docs/{doc_id}` | 获取 `doc.md`、`doc.meta.json`、`doc.md.proposed` 及双向关联 | `kb_cli.core.store` |
| `PUT /api/docs/{doc_id}` | 保存正文/元数据编辑并自动增量刷新索引 | `kb_cli.core.store + index` |
| `POST /api/docs/{doc_id}/upload` | 上传新版本原件，归档旧件并触发单篇增量治理 | `kb_cli.core.update` |
| `POST /api/docs/{doc_id}/merge` | 提交人工锁 Diff 合并结果，清理 `.proposed` | `kb_cli.core.merge` |
| `GET /api/reports/validation` | 获取最新质量校验与更新待办清单 | `kb_cli.core.validate` |
| `POST /api/governance/run` | 对单篇文档或目录重跑指定治理阶段 | `kb_cli.core.pipeline` |
