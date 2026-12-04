---
name: gov-validate
description: Run strict read-only quality gate validation against meta.schema.json, taxonomy.yaml, section bounds, relations, and secret leaks using kb-cli validate.
allowed-tools: Bash(kb-cli:*)
---

# gov-validate: 只读质量门禁校验

以严格只读模式校验知识库文档，输出结构化报告 `reports/validation-report.json`，绝不修改任何 `doc.meta.json` 或 `revision`。

## 允许的命令

```bash
# 全库严格校验
kb-cli validate --strict --json

# 单文档校验
kb-cli validate --doc <doc_id> --strict --json
```

## 校验项

1. **Schema 校验 (`meta_schema`)**：`doc.meta.json` 必须符合 `rules/meta.schema.json`。
2. **分类体系校验 (`taxonomy_invalid_pair`)**：`category` 与 `scenario` 组合必须存在于 `rules/taxonomy.yaml`。
3. **Git 来源坐标 (`missing_git_coords`)**：`source.source_type == "git"` 时必须包含 `source.git`。
4. **章节行号边界 (`section_line_bounds`)**：`sections[].start_line >= 1` 且 `start_line <= end_line <= total_lines`。
5. **关系引用完整性 (`broken_relation`)**：`relations[].target_doc_id` 必须指向实际存在的 `doc_id`。
6. **脱敏泄漏检查 (`redaction_leak`)**：扫描 `kb/docs/` 中的 `doc.md`，确保无未脱敏明文密钥/敏感信息。

## 退出码与修复指引

| 退出码 | 含义 | 处理建议 |
| --- | --- | --- |
| `0` | 校验通过 (`ok: true`) | 检查 `data.checked_docs`，可继续执行 `gov-index`。 |
| `1` | 运行错误 (`EXIT_ERROR`) | 检查工作区是否已初始化（`kb-cli.yaml`、`rules/`）。 |
| `2` | 质量门禁失败 (`EXIT_VALIDATION_FAILED` / `VALIDATION_FAILED`) | 读取 `errors[0].details.violations` 或 `reports/validation-report.json` 按 `rule` 修复：`taxonomy_invalid_pair` 修正 `kb/sources/registry.yaml` 映射；`section_line_bounds` 重跑 `kb-cli meta`；`broken_relation` 修正失效 `target_doc_id`；`redaction_leak` 补充脱敏规则后重跑 `ingest -> normalize -> meta`，最后重跑 `kb-cli validate --strict --json`。 |
