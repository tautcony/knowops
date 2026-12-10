---
name: gov-normalize
description: >-
  用于将 staging 内容确定性规范化为标准 Markdown。用户要求 normalize 时使用；对应 ingested.json 须存在。不用于模型改写、元数据更新或索引构建。
allowed-tools: Bash(kb-cli:*)
version: 1.0.0
---


# gov-normalize: 确定性 Markdown 规范化

将 `kb/sources/staging/` 中的已入库内容确定性规范化为标准 `doc.md`（单 H1 标题、连续不跳级 `##`/`###` 标题、代码块语言标注、标准化分段）。

## 作业流程与输入

```bash
# 规范化待处理文档
kb-cli normalize --changed --json

# 全量或按分类/文档重处理
kb-cli normalize --all --json
kb-cli normalize --doc <doc_id> --json
kb-cli normalize --reprocess --category code,product_doc --json
```

## 数据来源、人工锁与禁止事项

1. **纯确定性**：`kb-cli normalize` 不调用外部 LLM，保证相同输入产出完全一致的 `doc.md`。
2. **知识提炼入口分离**：若需对文档执行 LLM 知识提炼，不得在 `gov-normalize` 中自行改写正文，应引导至独立增强入口 `kb-cli extract submit` 或 `kb-cli pipeline run --with-llm`（当增强层启用时）。
3. **人类锁隔离**：当目标文档 `governance.lock_human_edits` 为 `true` 时，规范化与后续 `gov-meta` 不会覆盖已发布的 `doc.md`，而是写入 `doc.md.proposed` 等待人工合并。

## 输出契约与异常处理

| 退出码 | 含义 | 处理建议 |
| --- | --- | --- |
| `0` | 成功 (`ok: true`) | 检查 `data.normalized` 数量，继续执行 `gov-meta`。 |
| `1` | 运行错误 (`EXIT_ERROR`) | 确认 `kb/sources/staging/<doc_id>/ingested.json` 存在；若缺失，先运行 `kb-cli ingest --changed --json`。 |
