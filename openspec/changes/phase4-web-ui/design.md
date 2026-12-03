# Design: Phase 4 本地 Web 管理端（`kb-cli web`）

## Context

`kb_cli.core` 收口了全部确定性治理、查询与异步 Agent 提炼队列能力。Phase 4 通过 FastAPI 单进程同时托管静态前端与 HTTP API（仅监听 `127.0.0.1`，单机单用户无登录鉴权），前端采用 **Vite + Vue 3 + TypeScript + Naive UI + Monaco Editor**，提供 6 大路由视图与 YAML 配置中心。

## Goals / Non-Goals

**Goals:**
- 仅绑定 `127.0.0.1`，复用 `kb_cli.core` 与 `.kb-cli.lock`，保证 Web、Worker 与终端 CLI 行为一致且并发安全。
- 使用 Vite + Vue 3 + Naive UI + Monaco Editor 构建专业高效的本地工作台，覆盖同步、动态目录检索、双栏预览与源码编辑、Agent 提炼队列、Diff 合并及 YAML 配置中心。

**Non-Goals:**
- 首版不包含登录认证、Token、RBAC 角色权限体系或部门门户接入（仅限 `127.0.0.1` 本机单用户使用）。

## Decisions

1. **前后端一体化打包**：`web/` 下维护 Vite + Vue 3 + TS + Naive UI + Monaco Editor 源码，构建产物输出到 `kb_cli/web/static/`，由 FastAPI `StaticFiles` 托管并配置 SPA history fallback，用户执行 `kb-cli web` 即可零配置访问（无需额外起 Node 服务）。
2. **编辑器与渲染选型**：
   - `MonacoEditor`：用于 `/docs/:docId` Markdown 源码编辑与 `/config` 提炼启动提示词编辑。
   - `MonacoDiffEditor`：用于 `/quality`（`.proposed` 与 Agent `job_id` 候选左右对比合并）与 `/config` 保存前 YAML 变更预览。
   - `markdown-it` + `highlight.js` + `DOMPurify` + `mermaid`（`securityLevel: 'strict'`）负责安全预览。
3. **YAML 配置中心保留注释写回**：使用 `ruamel.yaml` 解析并写回 `kb-cli.yaml`、`sources/registry.yaml` 与 `rules/taxonomy.yaml`，通过文件内容哈希生成 `config_revision`，在 `.kb-cli.lock` (`LOCK_EX`) 内完成跨文件引用校验与原子替换（`os.replace`）。
4. **幂等批量队列提交与增量事件**：`POST /api/enhancement/jobs` 支持 `Idempotency-Key` 与逐篇 `expected_revision` 校验；`/jobs` 页面轮询摘要，抽屉详情通过 `after_event` 游标增量拉取阶段事件。

## Risks / Trade-offs

- **Monaco Editor 打包体积**：Monaco 默认体积较大，通过按需加载语言包（仅保留 `markdown`、`yaml`、`json`、`java`、`sql`、`shell` 等核心语言）与独立 chunk 分包控制首屏加载耗时。
- **YAML 手工编辑与 Web 并发**：通过 `config_revision` 哈希校验与 `409` 冲突提示保留页面草稿，避免静默覆盖手工修改。
