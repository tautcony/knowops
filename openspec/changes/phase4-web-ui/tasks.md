# Tasks: Phase 4 本地 Web 管理端（`kb-cli web`）

## 1. FastAPI 后端与安全底座

- [ ] 1.1 创建 `kb_cli/web/app.py` 与 `kb-cli web [--port 8765] [--open]` 命令入口，强制绑定 `127.0.0.1` 并验证启动可访问
- [ ] 1.2 实现只读 API（`GET /api/sources`、`GET /api/catalog`、`GET /api/search`、`GET /api/docs/{doc_id}`、`GET /api/codegraph`、`GET /api/reports/validation`），编写 FastAPI `TestClient` 单元测试
- [ ] 1.3 实现写操作 API（`POST /api/sources/{id}/sync`、`PUT /api/docs/{doc_id}`、`POST /api/docs/{doc_id}/upload`、`POST /api/docs/{doc_id}/merge`、`POST /api/governance/run`），验证 `expected_revision` `409` 拦截、`.kb-cli.lock` 互斥、路径穿越防护与脱敏漏检门禁

## 2. 轻量 SPA 前端与五大页面

- [ ] 2.1 搭建 `kb_cli/web/static/` SPA 框架，配置安全 Markdown 渲染（HTML sanitize）与 Mermaid `securityLevel: 'strict'`，验证恶意 `<script>` 标签被剥离
- [ ] 2.2 实现“数据源与同步面板”及“6 大类 25 场景知识目录与多维筛选”页面，联调 `/api/sources`、`/api/catalog`、`/api/search`
- [ ] 2.3 实现“双栏预览与在线维护（含上传新版）”、“跨类关联视图”及“质量与更新待办看板（含左右 Diff 合并）”，验证端到端编辑、上传与合并流程
