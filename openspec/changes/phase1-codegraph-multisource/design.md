# Design: Phase 1 多源同步完善与 CodeGraph 深化

## Context

在 Milestone 0 落地基础多源增量同步与 Java/SQL/Shell/PKG\PRC CodeGraph 后，Phase 1 将多源同步补全至生产可用水平，并将 CodeGraph 从单仓单语言解析深化为跨语言、跨仓库调用链连通与增量失效重建。

## Goals / Non-Goals

**Goals:**
- 补全 `sync --ref/--full`、Git 重命名追踪、非 Git 文件名版本归一与冲突检测、`kb-cli update` 显式替换与本地归档。
- 深化跨语言调用链解析（Shell → Java/SQL/PLSQL、Java JDBC/MyBatis/JPA → SQL/PKG/表）与按依赖图的增量边失效重算。

**Non-Goals:**
- 暂不接入 Word/PDF/Excel/OpenAPI 等富文档二进制解析器（属于 Phase 2）。

## Decisions

1. **Git `--ref` 快照隔离**：`--ref <tag|sha>` 使用临时 worktree 或 `git show` 读取目标快照内容，绝不修改默认分支在 `sources/sync-state.json` 中的 `fetched_commit_sha` / `processed_commit_sha`。
2. **归档边界**：`kb-cli update` 归档旧原件至 `sources/archive/<doc_id>/`，该目录已被 `.gitignore` 忽略且禁止进入 `kb/index/` 与问答 Agent 读取范围。
3. **跨语言链接与增量失效**：
   - 在 `kb-cli index` 阶段增加跨语言链接 Pass：将 Shell 调用的脚本/Java 主类/SQL 文件、`sqlplus` 调用的 `PKG.PRC`、以及 Java DAO 中的表名/存储过程名与 `code_symbols` 中的目标符号关联，命中后更新 `target_symbol_id` 与 `resolution_status=resolved`。
   - 对大仓变更仅重算受影响文件及其反向依赖边，保证事务一致性同时降低重建耗时。

## Risks / Trade-offs

- **动态拼接调用**：Shell 动态变量拼装命令或 Java 动态 SQL 字符串无法静态确定目标时，仍保持 `resolution_status: unresolved` 作为线索。
