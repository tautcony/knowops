# Tasks: Phase 3 治理与提问分析 Agent Skill 组

## 1. Part 1 数据治理 Skill 组

- [ ] 1.1 编写 `skills/governance/gov-sync/SKILL.md`、`gov-ingest/SKILL.md`、`gov-normalize/SKILL.md`，验证 frontmatter 与 `kb-cli --json` 调用示例完整
- [ ] 1.2 编写 `skills/governance/gov-meta/SKILL.md`、`gov-validate/SKILL.md`、`gov-index/SKILL.md`，验证包含退出口令与修复指引

## 2. Part 2 提问分析 Agent Skill 组

- [ ] 2.1 编写 `skills/agent/kb-browse/SKILL.md`、`kb-search/SKILL.md`、`kb-codegraph/SKILL.md`、`kb-fetch/SKILL.md`、`kb-expand/SKILL.md`，验证只读约束与 `--revision` 透传规则
- [ ] 2.2 编写主控编排 `skills/agent/kb-analyze/SKILL.md`，覆盖 6 项强制分析纪律与 4 段式标准回答结构

## 3. 排障问题评测校准

- [ ] 3.1 构建真实排障测试问题集（覆盖跨类排障、代码调用链、`needs_review` 标注、冲突并列与 `degraded_sources` 缺口披露）并运行回归校准
