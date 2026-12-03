# Design: Phase 2 首批高价值富文档解析器与 Agent 知识提炼

## Context

`taxonomy.yaml` 已升级为可配置知识类型与按文件扩展名路由的 `parsers: [{ formats, parser }]`，同时方案 [06_文档Agent知识提炼与任务队列设计.md](file:///Users/tautcony/repos/kb-cli/doc/06_文档Agent知识提炼与任务队列设计.md) 将大模型增强从 `normalize`/`meta` 同步内联调用解耦为异步、持久化的 CLI Agent 提炼任务队列。

## Goals / Non-Goals

**Goals:**
- 按 `taxonomy.yaml` 补全产品类（Word/PDF/Excel/OpenAPI/架构图）、日志类、测试类、版本类与配置类专用解析器，支持多章节/多 Sheet 拆分增量更新。
- 构建 `.kb-cli/jobs.sqlite` 持久化任务队列与 `kb-cli enhance worker`，接入首个 CLI Agent 适配器（Pi），支持可编辑启动提示词、`skills/enhancement/` 组合、证据校验与 `<!-- kb-cli:enhancement:start/end -->` 边界发布。
- 保证确定性治理与异步 Agent 提炼互不阻塞，且新基础正文发布时自动清理过期提炼章节并将 `llm_processing_state` 置为 `stale`。

**Non-Goals:**
- 不在 `normalize` / `meta` 阶段同步阻塞调用 LLM。
- 不在 Phase 2 交付 Web 配置中心与管理端界面（归入 Phase 4）。

## Decisions

1. **解析器插件接口**：所有解析器继承统一基类 `BaseParser.parse(raw_path, context) -> list[ParsedUnit]`，天然支持单文件返回多个 `ParsedUnit`（大文档/多 Sheet 拆分），每个单元携带独立 `sub_key` 与 `content_hash`。
2. **队列与索引解耦**：任务队列 `.kb-cli/jobs.sqlite`（SQLite WAL）独立于可重建的 `kb/index/index.sqlite`，任务输入快照和候选产物存放在 `.kb-cli/enhance/<job_id>/`，同文档同时仅允许一个活动/待合并任务（数据库唯一约束）。
3. **锁与租约分离**：Worker 领取任务通过 SQLite 事务写入租约并周期续租；等待 Pi Agent 执行期间**不持有** `.kb-cli.lock` 工作区锁，仅在最终校验、提交正文和刷新 `index.sqlite` 时短时持 `LOCK_EX` 并再次比对 `revision` 与输入指纹。
4. **Pi 适配器隔离执行**：以 `pi -p --mode json --no-session --skill <快照中的SKILL.md>` 启动子进程，运行环境仅开放任务快照目录与选定 Skill，关闭自动加载项目指令与通用执行工具，超时终止进程树。

## Risks / Trade-offs

- **扫描版 PDF / 复杂图表**：本地轻量库（`pypdf`/`python-docx`）对纯图片扫描 PDF 提取能力有限；此类文件若无可用文本应明确警告或记入 `unsupported`，不强行写入乱码。
- **Agent 幻觉防线**：Worker 强制校验每条 `fact` 的 `input_id`、行号区间与快照引文是否真实匹配，不通过则拒绝发布并记录失败原因。
