# Proposal: Phase 4 本地 Web 管理端（`phase4-web-ui`）

## Why

命令行虽然完备，但人工预览架构图与 Mermaid、双栏对照编辑（Monaco Editor）、上传新版、按 `job_id` 对人工锁与 Agent 提炼候选进行左右 Diff 合并、批量发起/追踪知识提炼任务，以及在网页端可视化维护 `kb-cli.yaml` / `sources/registry.yaml` / `rules/taxonomy.yaml`，需要一个单机本地 Web 工作台。首版固定仅监听 `127.0.0.1`，严格限定单机单用户，不引入登录鉴权与权限体系。

## What Changes

- 新增 `web/`（**Vite + Vue 3 + TypeScript + Naive UI + Monaco Editor**）前端工程，构建产物打包至 `kb_cli/web/static/`，由 FastAPI 单进程通过 `kb-cli web [--port <port>] [--open]` 托管并固定仅监听 `127.0.0.1`（无登录鉴权）。
- 完善文档与质量 HTTP API，新增 `job_id` 合并支持（`POST /api/docs/{doc_id}/merge`）与 `llm_processing_state` 筛选。
- 新增 **Agent 知识提炼与队列 API**：`GET /api/enhancement/profiles`、`GET /api/enhancement/jobs`、`POST /api/enhancement/jobs`（支持 `Idempotency-Key` 与批量 `docs: [{doc_id, expected_revision}]`）、`GET /api/enhancement/jobs/{job_id}`（含增量阶段事件 `after_event`）、`POST /api/enhancement/jobs/{job_id}/retry`、`POST /api/enhancement/jobs/{job_id}/cancel`。
- 新增 **YAML 配置中心 API 与可视化表单**：面向 `workspace`（`kb-cli.yaml`）、`sources`（`sources/registry.yaml`）、`taxonomy`（`rules/taxonomy.yaml`）的 `GET`/`validate`/`PATCH` API，支持 `expected_config_revision` 乐观锁 `409` 拦截、跨文件引用校验与保留注释的原子写回。
- 落地 6 大路由视图（`/sources`、`/catalog`、`/docs/:docId`、`/quality`、`/jobs`、`/config`）：Naive UI `NLayout` 布局、动态分类树、Monaco Markdown/YAML 编辑器、`MonacoDiffEditor` 左右合并与 YAML 预览、`DOMPurify` + Mermaid `securityLevel: 'strict'` 安全渲染。

## Capabilities

### New Capabilities

- `web-management-ui`: 单机回环 `kb-cli web` FastAPI 服务、Vite+Vue3+NaiveUI+Monaco SPA、文档/队列 HTTP API、乐观锁与上传/渲染安全机制（无登录鉴权）。
- `config-center`: YAML 配置中心（`workspace`/`sources`/`taxonomy` 校验、保留注释原子写回、`config_revision` 并发控制及可视化表单与 Monaco 预览）。

### Modified Capabilities

## Impact

- 新增 `web/`（Vite + Vue 3 + Naive UI + Monaco Editor 前端源码）与 `kb_cli/web/`（FastAPI 路由、配置中心服务、静态资源托管）及 `kb-cli web` 子命令。
- 复用 `kb_cli.core.*` 与 `kb_cli.core.enhance.*`，无独立业务数据库与权限系统。
- 新增 `fastapi`、`uvicorn`、`python-multipart`、`ruamel.yaml` Python 依赖及 `web/` Node 构建依赖。
