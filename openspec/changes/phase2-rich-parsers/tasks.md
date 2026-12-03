# Tasks: Phase 2 首批高价值富文档解析器与 Agent 知识提炼

## 1. 富文档与领域专用解析器

- [ ] 1.1 定义 `BaseParser` 多单元返回接口并支持 `source_key + "::" + sub_key` 拆分增量更新与子文档软删除，编写单元测试
- [ ] 1.2 实现 `doc_office.py`（Word `.docx` / PDF `.pdf` 章节提取）与 `doc_table.py`（Excel `.xlsx`/`.csv` 多 Sheet 数据字典/用户故事），编写解析单测
- [ ] 1.3 实现 `doc_api.py`（OpenAPI/Swagger/表格接口定义）与 `doc_diagram.py`（`assets/` 本地化与文字说明结构化），编写解析与资源路径单测
- [ ] 1.4 实现 `log_pattern.py`、`config_kv.py`、`test_excel.py`、`test_issue.py`、`release_log.py`、`release_artifact.py`、`release_scan.py` 及 `normalize --reprocess`（移除旧 `--with-llm` 内联参数），编写单元测试

## 2. 持久化队列、Pi 适配器与增强 Skill

- [ ] 2.1 实现 `kb-cli.yaml` `enhancement.profiles` 与 `taxonomy.yaml` `enhancement_profile` 解析，并编写首批 `skills/enhancement/extract-project-knowledge/SKILL.md` 与 `verify-source-evidence/SKILL.md`
- [ ] 2.2 实现 `.kb-cli/jobs.sqlite` 队列存储、单文档活动任务唯一约束、租约领取/续租及 `kb-cli enhance submit|list|status|retry|cancel|worker`，编写队列并发与重启恢复测试
- [ ] 2.3 实现 Pi CLI Agent 适配器（快照隔离、JSON 事件流解析、超时终止进程树）与 Mock Pi 集成测试

## 3. 证据校验、发布与状态流转

- [ ] 3.1 实现候选产物校验器（快照引文/行号核验、脱敏检查）、`<!-- kb-cli:enhancement:start/end -->` 章节渲染、`enhancement.last_applied` 与 `llm_processing_state`（`not_processed`/`current`/`stale`）计算
- [ ] 3.2 实现 `kb-cli pipeline run --with-llm [--profile <id>]` 自动入队、`kb-cli merge <doc_id> --job <job_id>`、基础文档更新清理旧章节与 `superseded` 并发冲突测试
