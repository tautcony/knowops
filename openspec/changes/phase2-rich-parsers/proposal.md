# Proposal: Phase 2 首批高价值富文档解析器与 LLM 增强（`phase2-rich-parsers`）

## Why

Milestone 0 仅支持纯文本白名单格式，现实团队中的产品类文档（Word/PDF/Excel/OpenAPI/架构图）、测试导出与版本/日志制品仍会进入 `unsupported` 清单。Phase 2 接入首批高价值富文档专用解析器、多章节/多 Sheet 拆分机制、模板升级重治理（`normalize --reprocess`）以及可选的 OpenAI 兼容接口（`--with-llm`）增强。

## What Changes

- 新增并注册 6 大类 25 场景专用解析器插件：`doc_office.py`（Word/PDF）、`doc_table.py`（Excel 数据字典/用户故事）、`doc_api.py`（OpenAPI/Swagger/接口文档）、`doc_diagram.py`（架构图/流程图资源本地化至 `assets/`）、`log_pattern.py`、`test_excel.py`、`test_issue.py`、`release_log.py`、`release_artifact.py`、`release_scan.py`、`config_kv.py`。
- 支持大文档/多 Sheet 拆分（`source_key + "::" + section_or_table_key`），仅重跑哈希变更子文档，已删章节/表自动标记 `deprecated`。
- 实现 `kb-cli normalize --reprocess --category <c1,c2>` 定向重治理能力。
- 实现 `--with-llm` 可选增强（调用 `kb-cli.yaml` 配置的 OpenAI 兼容接口，`KB_LLM_API_KEY` 仅走环境变量），严格保证在 `ingest` 前置脱敏完成后才调用；超时或格式非法时单篇标 `failed` 且不覆盖已发布正文。

## Capabilities

### New Capabilities

- `rich-doc-parsers`: Word、PDF、Excel、OpenAPI 与架构图/日志/测试/版本专用解析器，多章节/多 Sheet 拆分增量更新，以及 `normalize --reprocess` 模板重治理。
- `llm-enhancement`: 基于 OpenAI 兼容接口的 `--with-llm` 润色与摘要/关系补全、环境变量凭据注入、前置脱敏约束与失败容错机制。

### Modified Capabilities

## Impact

- 新增 `kb_cli/parsers/` 下各专用解析器模块与 `kb_cli/core/llm.py`。
- 引入文档解析依赖（如 `python-docx`、`openpyxl`、`pypdf`/`pymupdf`、`httpx`/`openai`）。
- 未实现专用解析器的二进制格式仍明确记入 `reports/sync-report.json` 的 `unsupported` 清单。
