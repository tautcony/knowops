# Tasks: Phase 4 本地 Web 管理端（`kb-cli web`）

## 1. FastAPI 后端、队列 API 与安全底座

- [x] 1.1 创建 `kb_cli/web/app.py` 与 `kb-cli web [--port <port>] [--open]` 命令入口（默认读 `kb-cli.yaml` `web.port`，固定绑定 `127.0.0.1`，无登录鉴权，托管 `kb_cli/web/static/` SPA）
- [x] 1.2 实现文档、目录、检索、CodeGraph 与校验 API（含 `POST /api/docs/{doc_id}/merge` 支持 `job_id`、`expected_revision` `409` 拦截、`.kb-cli.lock` 互斥、上传路径穿越与脱敏门禁）
- [x] 1.3 实现 Agent 知识提炼队列 API（`/api/enhancement/profiles`、`/api/enhancement/jobs`、`Idempotency-Key`、增量阶段事件 `after_event`、`retry`/`cancel`），编写 FastAPI `TestClient` 单元测试

## 2. YAML 配置中心服务

- [x] 2.1 实现配置中心 API（`GET/validate/PATCH /api/config/{config_id}` 面向 `workspace`/`sources`/`taxonomy`、`config_revision` 哈希乐观锁 `409`、跨文件引用校验与 `ruamel.yaml` 保留注释原子写回），编写并发冲突与注释保留测试

## 3. Vite + Vue 3 + Naive UI + Monaco 前端

- [x] 3.1 初始化 `web/` 工程（Vite + Vue 3 + TypeScript + `vue-router` + `pinia` + `naive-ui` + `monaco-editor`），配置按需语言包与 `kb_cli/web/static/` 构建输出，搭建 `NLayout` 主导航与 Worker 心跳状态栏
- [x] 3.2 封装安全 Markdown 预览组件（`markdown-it` + `highlight.js` + `DOMPurify` + `mermaid` `securityLevel: 'strict'`）、`MonacoEditor` 与 `MonacoDiffEditor` 组件，验证恶意 `<script>` 剥离
- [x] 3.3 实现 `/sources`（数据源同步与抽屉日志）、`/catalog`（`NTree` 动态分类树 + `NDataTable` + 批量提交提炼）与 `/docs/:docId`（`NSplit` 双栏预览/源码编辑、Metadata 表单、上传新版、提炼记录、跨类关联 & CodeGraph）
- [x] 3.4 实现 `/quality`（待办看板与 `MonacoDiffEditor` 左右合并弹窗）、`/jobs`（任务队列与 `after_event` 抽屉）及 `/config`（4 组配置表单、`MonacoEditor` 提示词编辑、`MonacoDiffEditor` YAML 预览与 `409` 草稿保留），完成端到端联调测试
