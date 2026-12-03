# Design: Phase 3 治理与提问分析 Agent Skill 组

## Context

`kb-cli` 收口了全部确定性操作与 `--json` 输出协议。`skills/` 目录作为薄规则与编排层，需要兼容 Antigravity、Claude Code、Codex 等主流 Agent 的 `SKILL.md` 规范，同时通过真实排障问题集验证召回率与引用准确率。

## Goals / Non-Goals

**Goals:**
- 编写 6 个治理 Skill 与 6 个问答分析 Skill 的 `SKILL.md`，保持极简、无冗余脚本。
- 在 `kb-analyze/SKILL.md` 中严格固化渐进式取数与 6 项分析纪律。
- 建立包含典型排障问题（如 `ORA-01555` 跨 Java/PKG/批量接口/配置/历史缺陷关联分析、零命中 `degraded_sources` 区分等）的评测基准集。

**Non-Goals:**
- 不在 `skills/` 中编写独立 Python/Shell 业务逻辑脚本（全部复用 `kb-cli --json`）。

## Decisions

1. **Frontmatter 与跨平台兼容**：每个 `SKILL.md` 采用标准 YAML frontmatter（`name`、`description`、`allowed-tools`），`allowed-tools` 仅声明 `Bash(kb-cli:*)`（其中 `skills/agent/` 进一步在指令中限定只读子命令白名单）。
2. **放宽召回护栏**：`kb-analyze/SKILL.md` 明确区分“Agent 自动推断的过滤条件（零命中时可放宽重查）”与“用户显式指定的过滤条件（严禁丢弃）”。

## Risks / Trade-offs

- **宿主环境硬隔离**：`SKILL.md` 属于行为规范，若宿主 Agent 额外开放通用 Shell/文件工具，需由宿主工具/路径白名单配合才能实现硬隔离（文档已明确说明此边界）。
