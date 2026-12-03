# Tasks: Phase 1 多源同步完善与 CodeGraph 深化

## 1. 高级多源同步与显式更新

- [x] 1.1 在 `kb-cli sync` 中实现 `--ref <tag|sha>` 只读快照模式与 `--full` 全量重扫，编写测试验证默认分支水位不被改写
- [x] 1.2 实现 Git `R`（重命名）追踪逻辑更新 `source.git.file_path` 与 `source_key`，编写测试验证重命名后 `doc_id` 与 `curated` 保留
- [x] 1.3 实现非 Git 文件名 `source_key_normalize_patterns` 后缀归一与 `source_key_conflict_policy` 冲突检测，编写冲突阻断测试
- [x] 1.4 实现 `kb-cli update <doc_id> --file <new_file> [--force]` 与 `sources/archive/<doc_id>/` 归档，编写测试验证归档与人工锁交互
- [x] 1.5 对齐新版契约（`taxonomy.yaml` `parsers` 多格式路由、`meta.schema.json` `taxonomy_code` 与 `enhancement`、`index_schema.sql` `llm_processing_state` 事务迁移与回填、`ingest --type`、`pipeline_version` 计算），编写回归测试验证兼容性

## 2. 跨语言 CodeGraph 深化与增量失效

- [x] 2.1 实现跨语言调用链解析（Shell → Java/SQL/PLSQL、Java DAO/JDBC → PLSQL/表），编写跨语言 `callers`/`callees` 连通测试
- [x] 2.2 实现基于依赖图的 CodeGraph 增量失效与局部边重算，编写测试验证修改被调用方后调用方边状态同步更新且无残留脏边
