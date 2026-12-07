## Why

运行中的 `kb-cli` 应当能将查询技能和 MCP 接入当前工程。可执行文件的安装由离线包脚本负责。

## What Changes

- `kb-cli install` 提供终端多选、离线命令放置选项、工程或用户范围选择、文件写入结果和完成后的引导。
- 离线包继续通过随包脚本安装、检查和卸载可执行文件。

## Capabilities

### New Capabilities

- `project-agent-install`：在工程内安装查询技能并生成各宿主的 MCP 接入配置。

## Impact

影响 CLI、离线安装脚本、工程 Agent 配置和使用文档。
