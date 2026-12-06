---
name: kb-expand
description: Expand explicit document relations and optional shared-entity candidates via kb-cli expand in strict read-only mode.
allowed-tools: Bash(kb-cli:*)
---

# kb-expand: 只读关系图与实体线索扩展

通过 `kb-cli expand` 从已知核心文档出发，沿显式声明的 `doc_relations`（`out`/`in`/`both`）或共享实体候选（`--include-entity-candidates`）扩展关联上下文。

## 只读权限边界

- **仅允许只读命令**：`browse`、`search`、`graph`、`codegraph`、`fetch`、`expand`、`source status`。
- **严禁**：读取 `kb/sources/archive/`，或调用任何写入命令（`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`init`、`source add`、`pipeline run`）。

## 命令示例

```bash
# 扩展 1 跳显式双向关联
kb-cli expand <doc_id> --depth 1 --direction both --json

# Include relationships that were rejected in review
kb-cli expand <doc_id> --include-rejected --json

# 同时返回共享实体候选，并包含待审核文档
kb-cli expand <doc_id> --depth 2 --direction out --include-entity-candidates --include-needs-review --json
```

## 关键规则

1. **驳回关系默认隐藏**：`expand` 与文档详情默认省略已驳回关系；仅在需要审阅这些决定时传 `--include-rejected`（文档详情 API 使用 `include_rejected=true`）。`search --related-to` 与全局关系图也默认只使用未驳回的关系。
2. **区分强关系与弱线索**：
   - `data.explicit_relations[]`：经过治理校验的显式关联，可作为强关联路径继续 `kb-fetch` 核实。
   - `data.shared_entity_candidates[]`：仅基于共享实体名的弱线索，**不得**直接视为因果/调用关系，必须经 `kb-fetch` 读取正文验证后才可引用。
3. **状态透明**：注意每条扩展结果中的 `update_state`（若为 `needs_review` 需后续标注 `[待审核]`）及顶层 `degraded_sources`。
