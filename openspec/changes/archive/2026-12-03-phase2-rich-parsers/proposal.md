# Proposal: Phase 2 首批高价值富文档解析器与 Agent 知识提炼（`phase2-rich-parsers`）

## Why

Milestone 0 仅支持纯文本白名单格式，现实团队中的产品类文档（Word/PDF/Excel/OpenAPI/架构图）、测试导出与版本/日志制品仍会进入 `unsupported` 清单；同时，确定性治理入库后的高价值文档需要通过可配置、可追溯、异步持久化的 CLI Agent 知识提炼（而非在 `normalize`/`meta` 中内联调用模型）来抽取业务规则、冲突与待确认项。

## What Changes

- 按 `rules/taxonomy.yaml` 的格式路由（`parsers: [{ formats, parser }]`）新增并注册专用解析器插件：`doc_office.py`（Word/PDF）、`doc_table.py`（Excel/CSV 数据字典与用户故事）、`doc_api.py`（OpenAPI/Swagger/接口文档）、`doc_diagram.py`（架构图/流程图资源本地化至 `assets/`）、`log_pattern.py`、`test_excel.py`、`test_issue.py`、`release_log.py`、`release_artifact.py`、`release_scan.py`、`config_kv.py`。
- 支持大文档/多 Sheet 拆分（`source_key + "::" + section_or_table_key`），仅重跑哈希变更子文档，已删章节/表自动标记 `deprecated`，以及 `kb-cli normalize --reprocess --category <c1,c2>`。
- 落地 [06_文档Agent知识提炼与任务队列设计.md](file:///Users/tautcony/repos/kb-cli/doc/06_文档Agent知识提炼与任务队列设计.md)：
  - `kb-cli.yaml` 命名 `enhancement.profiles`（启动提示词、`skills/enhancement/` 组合、Pi 适配器与模型、超时/重试/并发）与 `taxonomy.yaml` `enhancement_profile` 绑定。
  - 首批内置增强 Skill：`skills/enhancement/extract-project-knowledge/SKILL.md` 与 `skills/enhancement/verify-source-evidence/SKILL.md`。
  - `.kb-cli/jobs.sqlite` 持久化队列与 `.kb-cli/enhance/<job_id>/` 任务快照，新增 `kb-cli enhance submit|list|status|retry|cancel|worker` 及 `kb-cli pipeline run --with-llm [--profile <id>]`（入库后自动入队）。
  - 候选证据校验、`<!-- kb-cli:enhancement:start/end -->` 边界渲染、`enhancement.last_applied` 与 `llm_processing_state`（`not_processed`/`current`/`stale`），以及 `kb-cli merge <doc_id> --job <job_id>`。

## Capabilities

### New Capabilities

- `rich-doc-parsers`: Word、PDF、Excel、OpenAPI 与架构图/日志/测试/版本专用解析器，按工作区类型格式路由，多章节/多 Sheet 拆分增量更新，以及 `normalize --reprocess` 模板重治理。
- `agent-knowledge-enhancement`: 命名提炼配置与 `skills/enhancement/`、Pi CLI Agent 适配器、`.kb-cli/jobs.sqlite` 持久化队列与 Worker、证据校验发布、`llm_processing_state` 状态机及按 `job_id` 合并。

### Modified Capabilities

## Impact

- 新增 `kb_cli/parsers/` 专用解析器、`kb_cli/core/enhance/`（队列、Worker、Pi 适配器、证据校验与发布）、`skills/enhancement/` 首批 Skill。
- 更新 `kb_cli/cli.py`（`enhance` 子命令组、`merge --job`、`pipeline run --with-llm --profile`）并移除旧设计中 `normalize`/`meta` 的 `--with-llm` 内联参数。
- 依赖：`python-docx`、`openpyxl`、`pypdf` 等解析库及外部 `pi` CLI 运行时。
