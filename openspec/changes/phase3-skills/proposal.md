# Proposal: Phase 3 治理与提问分析 Agent Skill 组（`phase3-skills`）

## Why

所有确定性操作已收口至 `kb-cli`，但要让 Antigravity、Claude Code、Codex 等 AI Agent 可靠执行数据治理编排与多源排障问答（避免把整库塞入上下文、避免凭摘要拍脑袋作答、保证精确引用与缺口披露），需要落地 `skills/governance/` 与 `skills/agent/` 两套极简、标准化的 `SKILL.md` 规则层并用真实排障问题集完成校准。

## What Changes

- 创建 Part 1 数据治理 Skill 组（`skills/governance/`）：`gov-sync`、`gov-ingest`、`gov-normalize`、`gov-meta`、`gov-validate`、`gov-index`，全部通过 `kb-cli <cmd> --json` 驱动（`gov-ingest` 按知识类型格式路由与配置化 CodeGraph 分发；`gov-normalize`/`gov-meta` 保持纯确定性，知识提炼由 `kb-cli enhance submit` 或 `pipeline run --with-llm` 异步执行）。
- 创建 Part 2 提问分析 Agent Skill 组（`skills/agent/`）：`kb-browse`、`kb-search`、`kb-codegraph`、`kb-fetch`、`kb-expand`、`kb-analyze`，严格限定只读命令权限，禁止访问 `sources/archive/` 或调用治理写入命令。
- 在 `kb-analyze/SKILL.md` 中固化 6 项强制分析纪律（禁止凭摘要下结论、对 Agent 知识提炼章节发现的事实须按标注来源定位回核基础正文/契约/代码符号、代码优先 CodeGraph、透传 `revision` 与标准引用格式、`[待审核]` 与 `curated.notes` 透明处理、放宽召回规则与冲突并列展示、`degraded_sources` 缺口分类披露与标准回答结构）。
- 建立真实排障问题评测集与 Skill 行为校验清单。

## Capabilities

### New Capabilities

- `governance-skills`: Part 1 数据治理 Skill 组（`gov-sync`、`gov-ingest`、`gov-normalize`、`gov-meta`、`gov-validate`、`gov-index`）的 `SKILL.md` 规范与 `kb-cli --json` 编排契约。
- `agent-analysis-skills`: Part 2 只读提问分析 Skill 组（`kb-browse`、`kb-search`、`kb-codegraph`、`kb-fetch`、`kb-expand`、`kb-analyze`）的渐进式取数流程、强制引用与缺口披露规范。

### Modified Capabilities

## Impact

- 新增 `skills/governance/*/SKILL.md`（6 个）与 `skills/agent/*/SKILL.md`（6 个）。
- 新增面向 Agent 问答召回与引用准确率的评测用例集。
