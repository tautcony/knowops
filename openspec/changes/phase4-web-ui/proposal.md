# Proposal: Phase 4 本地 Web 管理端（`phase4-web-ui`）

## Why

命令行虽然完备，但人工预览架构图与 Mermaid、双栏对照编辑元数据与 `curated` 批注、上传非 Git 文档新版本、以及在人工锁冲突时做左右 Diff 合并，在可视化工作台中效率更高。Phase 4 通过单命令 `kb-cli web [--port 8765] [--open]` 启动单机回环 Web 管理端，直接复用 `kb_cli.core` 提供一致体验。

## What Changes

- 新增 `kb_cli/web/` 模块（FastAPI 后端 + 打包托管的轻量 SPA 静态前端），由 `kb-cli web` 启动并固定仅监听 `127.0.0.1`。
- 实现 11 个本地 HTTP API：`GET /api/sources`、`POST /api/sources/{id}/sync`、`GET /api/catalog`、`GET /api/search`、`GET /api/docs/{doc_id}`、`PUT /api/docs/{doc_id}`、`POST /api/docs/{doc_id}/upload`、`POST /api/docs/{doc_id}/merge`、`GET /api/codegraph`、`GET /api/reports/validation`、`POST /api/governance/run`。
- 实现 5 大核心页面：数据源与同步面板、6 大类 25 场景知识目录与多维筛选、双栏预览与在线维护（含上传新版本）、跨类关联视图、质量与更新待办看板（含左右 Diff 合并）。
- 强制单机安全与并发约束：`expected_revision` 乐观锁（`409 Conflict`）、`.kb-cli.lock` 写锁串行化、上传文件名防路径穿越与体积限制、落盘前脱敏漏检校验、前端 HTML sanitize 与 Mermaid `securityLevel: 'strict'`。

## Capabilities

### New Capabilities

- `web-management-ui`: 单机回环 `kb-cli web` FastAPI 服务、11 个 HTTP API、5 大管理页面、乐观锁防覆盖、文件锁互斥与上传/渲染安全机制。

### Modified Capabilities

## Impact

- 新增 `kb_cli/web/`（FastAPI 路由、请求/响应模型、静态前端资源）及 `kb-cli web` 子命令。
- 复用 `kb_cli.core.*` 全量能力，无独立数据库。
- 新增 `fastapi`、`uvicorn`、`python-multipart` 运行依赖。
