---
name: kb-codegraph
description: Query structured multi-language CodeGraph symbols and call/table/config edges via kb-cli codegraph in strict read-only mode.
allowed-tools: Bash(kb-cli:*)
---

# kb-codegraph: 只读结构化代码调用链查询

通过 `kb-cli codegraph` 查询 `index.sqlite` 中的多语言（`java`、`sql`、`shell`、`plsql`）符号表与调用/继承/表读写/配置引用边。

## 只读权限边界

- **仅允许只读命令**：`browse`、`search`、`graph`、`codegraph`、`fetch`、`expand`、`source status`。
- **严禁**：读取 `kb/sources/archive/`，或调用任何写入命令（`sync`、`ingest`、`normalize`、`meta`、`index`、`merge`、`review`、`update`、`init`、`source add`、`pipeline run`）。

## 命令示例

```bash
# 查询符号定义
kb-cli codegraph "BatchSettleService" --mode symbol --json

# 查询调用方 / 被调用方 / 双向引用
kb-cli codegraph "PKG_BATCH_SETTLE.RUN_DAILY" --mode callers --depth 2 --json
kb-cli codegraph "runDaily" --mode callees --lang java --depth 2 --json
kb-cli codegraph "SettleJob" --mode refs --repo core-backend-git --json

# 查询数据库表读写与配置键消费方
kb-cli codegraph "T_SETTLE_DETAIL" --mode tables --json
kb-cli codegraph "batch.settle.fetch_size" --mode config --include-needs-review --json
```

## 关键规则

1. **代码问题优先入口**：涉及方法调用链、接口实现、表读写（`reads_table`/`writes_table`）、配置项消费（`uses_config`）时，优先使用 `kb-codegraph` 获取结构化精确边，再结合 `kb-fetch` 查看对应 `doc_id` 的代码正文。
2. **区分 `resolved` 与 `unresolved`**：`edges[].resolution_status == "unresolved"` 的边仅代表静态解析线索，**不得**作为已确认的运行时调用链下结论，必须标注为待核实线索。
3. **未就绪降级**：若返回 `CODEGRAPH_NOT_READY`，说明尚无已索引的代码符号，应回退到 `kb-search` 与 `kb-fetch` 并在缺口项中披露。
4. **版本号透传**：记录命中的 `symbols[].doc_id`、`file_path`、`start_line`、`end_line` 与 `commit_sha`，通过 `kb-search` / `kb-fetch --revision` 核对最终引用行号。
