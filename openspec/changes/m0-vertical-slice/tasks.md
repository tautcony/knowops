# Tasks: Milestone 0 首版纵向切片（`m0-vertical-slice`）

## 1. 工程骨架与契约初始化

- [x] 1.1 创建 `pyproject.toml`、`kb_cli/__init__.py`、`kb_cli/cli.py`（注册 `kb-cli` 入口与全局 `--root`/`--json` 协议封装），验证 `kb-cli --help` 正常输出
- [x] 1.2 实现 `kb-cli init` 与默认规则复制（`doc/contracts/` 与 `doc/templates/` 复制至 `rules/`，生成 `kb-cli.yaml` 与 `.gitignore`），编写单元测试验证幂等重跑不覆盖已有配置
- [x] 1.3 实现 `kb-cli source list/add/status` 读写 `sources/registry.yaml` 与 `sources/sync-state.json`，验证明文密钥校验与 JSON 输出格式

## 2. 同步、前置脱敏与治理流水线

- [x] 2.1 实现 `.kb-cli.lock` 读写锁封装（`LOCK_SH`/`LOCK_EX`）与 `kb-cli sync`（Git clone/sparse-checkout/fetch/diff + 本地目录 SHA-256 扫描 + `unsupported` 报告），编写测试验证幂等同步与 `unsupported` 不阻塞水位
- [x] 2.2 实现 `kb-cli ingest`（纯文本白名单分发 + 正则前置脱敏 `<REDACTED:TYPE>`）与 `kb-cli normalize`（确定性模板规整，单 H1、无跳级标题），编写脱敏与规整单元测试
- [x] 2.3 实现 `kb-cli meta`（提取 `sections` 行号、`content_hash`、Git 坐标，严禁覆盖 `curated`）与人工锁 `.proposed` 隔离写入，编写测试验证 `curated` 保留与 `lock_human_edits` 行为
- [x] 2.4 实现 `kb-cli merge`（`--diff`/`--accept-proposed`/`--keep-human`）与 `kb-cli review`（状态流转、`--lock`/`--unlock`），编写测试验证 `--keep-human` 后重跑不重复生成候选稿及退出码 `3`

## 3. 校验门禁、SQLite 索引与多语言 CodeGraph

- [x] 3.1 实现 `kb-cli validate`（`meta.schema.json`、`taxonomy.yaml` 组合、`sections` 行号、断链、脱敏漏检），验证只读无副作用及退出码 `2`
- [x] 3.2 实现 `kb-cli index`（基于 `index_schema.sql` 建表、单事务刷新 7 张表、`generation_id` 递增、导出 `catalog.json`、`--rebuild` 恢复），验证 `committing` 中断恢复与原子替换顺序
- [x] 3.3 实现多语言 CodeGraph 解析器（`code_java.py`、`code_sql.py`、`code_shell.py`、`code_pkg_prc.py`）与 `repo_id` 事务级重建（重载签名区分、调用/表读写/配置引用边、`unresolved` 标注与 `commit_sha` 定位），编写各语言符号与边单元测试
- [x] 3.4 实现 `kb-cli pipeline run` 一键串联 `sync → ingest → normalize → meta → validate → index`

## 4. 只读查询命令与 M0 端到端验收

- [x] 4.1 实现 `kb-cli browse` 与 `kb-cli search`（SQLite 缩圈 + 定向 `rg`、支持 2 字中文词/错误码/`--regex`、`include_needs_review` 与 `degraded_sources`）
- [x] 4.2 实现 `kb-cli fetch`（`LOCK_SH` + `--revision` 校验防错行）、`kb-cli expand`（显式关联与实体候选）与 `kb-cli codegraph`（`symbol`/`callers`/`callees`/`refs`/`tables`/`config`、`--lang` 过滤与 `CODEGRAPH_NOT_READY`）
- [x] 4.3 构建 M0 端到端集成测试（样例 Git 代码仓含 Java/SQL/Shell/PKG + 本地 Markdown 目录），验证 5 项验收标准全部通过
