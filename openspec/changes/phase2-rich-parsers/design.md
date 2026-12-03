# Design: Phase 2 首批高价值富文档解析器与 LLM 增强

## Context

`taxonomy.yaml` 预留了 6 大类 × 25 场景对应的 15 个解析器名称。M0 阶段仅启用纯文本白名单兜底，其余富文档记为 `unsupported`。Phase 2 按插件契约逐一补全专用解析器，并在确定性底座之上叠加可选的 OpenAI 兼容接口增强。

## Goals / Non-Goals

**Goals:**
- 按 `taxonomy.yaml` 注册表实现产品类（Word/PDF/Excel/OpenAPI/架构图）、日志类、测试类、版本类与配置类专用解析器。
- 支持多章节/多 Sheet 拆分增量更新（`source_key::subkey`）与 `normalize --reprocess`。
- 实现 `kb_cli/core/llm.py`（OpenAI 兼容 Chat Completions 客户端），保证先脱敏后外发、失败不覆盖已发布正文。

**Non-Goals:**
- 不引入重型外部服务（如独立 OCR 集群、向量库或矿池式文档转换服务）。
- 不允许 LLM 修改 `curated` 人工区或绕过 `validate` 门禁。

## Decisions

1. **解析器插件接口**：所有解析器继承统一基类/协议 `BaseParser.parse(raw_path, context) -> list[ParsedUnit]`，天然支持单文件返回多个 `ParsedUnit`（即大文档/多 Sheet 拆分），每个单元携带独立 `sub_key` 与 `content_hash`。
2. **资源本地化**：`doc_diagram.py` 将图片/架构图复制到 `kb/docs/<cat>/<scn>/<doc_id>/assets/`，并在 `doc.md` 中生成 `./assets/<filename>` 引用及结构化文字说明占位/提取段。
3. **LLM 容错与幂等**：`kb_cli/core/llm.py` 使用 `httpx` 调用 `/chat/completions`，对 `meta --with-llm` 强制校验 JSON 输出结构（合法 `tags`/`relations`/`summary`），非法或超时即抛出可恢复异常使任务落入 `failed`。

## Risks / Trade-offs

- **扫描版 PDF / 复杂图表**：纯本地轻量库（`pypdf`/`python-docx`）对纯图片扫描 PDF 提取能力有限；此类文件若无可用文本且未配置多模态能力，应在 `doc_office.py` 中明确记录警告或保留 `unsupported` 提示，不强行写入乱码。
