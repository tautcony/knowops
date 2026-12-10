# Proposal

## Why

日常治理由 CLI 和 Web 的流水线完成。六份仓库内的治理技能主要提供人工排障线索，重复维护的解析格式和索引细节已与实现产生偏差。

## What Changes

- 把同步水位、解析和规范化、校验、人工合并及索引恢复的处理步骤整合进 `doc/03`，从 README 的治理流水线章节直达。
- **BREAKING**：移除六份仓库内治理技能。引用这些文件的维护流程改为引用 `doc/03` 的排障章节。
- 清理对旧技能目录的维护说明和测试，保留查询及提炼技能的测试。

## Capabilities

### New Capabilities

### Modified Capabilities

- `governance-skills`：撤销提供六份治理技能的要求并退役该能力规范。

## Impact

涉及 README、治理与技能文档、仓库维护说明和技能测试。CLI、Web、MCP、技能发布及治理流水线的运行行为保持原状。
