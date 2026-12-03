# Design: Phase 4 本地 Web 管理端（`kb-cli web`）

## Context

`kb-cli` 的所有核心能力均封装在 `kb_cli.core` 中。`kb-cli web` 作为单机本地管理端，通过 FastAPI 单进程同时托管静态前端资源与 JSON API，避免前后端分离部署的复杂度。

## Goals / Non-Goals

**Goals:**
- 仅绑定 `127.0.0.1`，复用 `kb_cli.core` 与 `.kb-cli.lock`，保证 Web 与终端 CLI 行为一致且并发安全。
- 提供完整的 5 大管理页面与 11 个 API，打通双栏编辑、上传新版、人工锁 Diff 合并与质量看板。

**Non-Goals:**
- 不支持多用户认证/鉴权与局域网/公网暴露（首版严格限定单机单用户）。

## Decisions

1. **FastAPI + 单进程静态托管**：后端使用 FastAPI + Uvicorn（`host="127.0.0.1"`），前端构建产物或原生轻量 SPA（如 ESM + Tailwind/轻量组件 + marked/DOMPurify + Mermaid `securityLevel: 'strict'`）直接打包在 `kb_cli/web/static/` 下。
2. **并发与锁一致性**：Web 写接口在异步路由中通过线程池或同步锁调用 `kb_cli.core` 的 `LOCK_EX` 写操作，先校验 `expected_revision`，再落盘并刷新 `index.sqlite` + `catalog.json`。
3. **XSS 与上传防护**：Markdown 渲染前强制经过 HTML sanitize，禁用 `<script>` 与 `on*` 内联事件；上传接口仅取 `Path(filename).name` 并校验扩展名与大小上限。

## Risks / Trade-offs

- **长时间同步阻塞**：`POST /api/sources/{id}/sync` 与 `POST /api/governance/run` 耗时较长时可能阻塞请求；可在单进程内记录任务状态或流式返回日志，同时通过 `.kb-cli.lock` 防止并发写冲突。
