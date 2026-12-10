# project-agent-install Specification

## Purpose
Provides interactive project- or user-scoped Agent integration setup and manages offline binary installation through bundled scripts.

## Requirements

### Requirement: Install project Agent integrations
The CLI SHALL install packaged read-only query skills and prepare the selected Agents to use the workspace's stdio MCP server. The installer SHALL preserve existing workspace configuration and unrelated Agent settings.

#### Scenario: Select Agents from a terminal
- **WHEN** the user invokes `kb-cli install` on a terminal without selecting an Agent
- **THEN** it lists Codex, Pi, and iCode, preselects detected Agents, and accepts arrow keys, Space, and Enter to select Agents
- **AND** an empty selection or cancellation leaves the project unchanged

#### Scenario: Follow interactive installation progress
- **WHEN** the user selects Agents in the terminal
- **THEN** the CLI offers to place an extracted standalone executable in its user command directory when applicable and lets the user choose project or user scope
- **AND** it waits to write files until the interactive choices are confirmed
- **AND** it reports the outcome of each configuration write and the next actions after setup
- **AND** if a step fails, the CLI reports the failing step and stops

#### Scenario: Configure all projects
- **WHEN** the user selects global scope
- **THEN** the installer writes the selected user MCP configurations and shared query skills without initializing the invoker's project
- **AND** queries from the globally configured MCP server use the host's working directory and retain the CLI's workspace error when it is uninitialized

#### Scenario: Select Agents explicitly
- **WHEN** the user selects one or more Agents with `--agent`
- **THEN** the installer initializes the workspace if needed and installs the query skills and managed project instructions
- **AND** it merges the service entry into the selected Codex and Pi project configurations and prepares a project-bound iCode profile if selected

#### Scenario: Request installation without a selection in automation
- **WHEN** the CLI is invoked noninteractively or with `--json` and no Agent is selected
- **THEN** it returns an error before writing any files

### Requirement: Manage offline binaries through the bundled scripts
The offline installer scripts SHALL continue installing, checking and uninstalling their bundled binary through an entry point omitted from public CLI help.

#### Scenario: Discover the public install command
- **WHEN** the user views CLI help
- **THEN** `install` describes Agent setup and exposes the scope and optional executable placement flags
