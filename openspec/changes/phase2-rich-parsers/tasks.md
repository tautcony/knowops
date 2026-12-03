# Tasks: Phase 2 首批高价值富文档解析器与 LLM 增强

## 1. 产品类与富文档解析器

- [ ] 1.1 定义 `BaseParser` 多单元返回接口并支持 `source_key + "::" + sub_key` 拆分增量更新与子文档软删除，编写单元测试
- [ ] 1.2 实现 `doc_office.py`（Word `.docx` / PDF `.pdf` 章节提取）与 `doc_table.py`（Excel `.xlsx` 多 Sheet 数据字典/用户故事），编写解析单测
- [ ] 1.3 实现 `doc_api.py`（OpenAPI/Swagger/表格接口定义）与 `doc_diagram.py`（`assets/` 本地化与文字说明结构化），编写解析与资源路径单测

## 2. 日志、测试、版本与配置专用解析器

- [ ] 2.1 实现 `log_pattern.py`（联机/批量日志模式聚合与脱敏）与 `config_kv.py`（环境变量/配置文件键值解析与脱敏），编写脱敏覆盖测试
- [ ] 2.2 实现 `test_excel.py`、`test_issue.py` 与 `release_log.py`、`release_artifact.py`、`release_scan.py`，编写各类样例文件解析单测
- [ ] 2.3 实现 `kb-cli normalize --reprocess --category <c1,c2>` 定向重治理并验证与人工锁兼容性

## 3. OpenAI 兼容 LLM 增强

- [ ] 3.1 实现 `kb_cli/core/llm.py`（读取 `kb-cli.yaml` `llm` 配置与 `KB_LLM_API_KEY` 环境变量），编写 Mock HTTP 单元测试
- [ ] 3.2 在 `normalize --with-llm` 与 `meta --with-llm` 接入 LLM 增强，验证前置脱敏顺序及超时/非法 JSON 时保留旧发布版本并标记 `failed`
