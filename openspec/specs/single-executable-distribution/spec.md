# single-executable-distribution Specification

## Purpose
Distribute kb-cli as one portable executable per platform with the resources required to use it offline.

## Requirements

### Requirement: Single-file offline release

Each platform archive SHALL contain a standalone executable named `kb-cli` or `kb-cli.exe` with the runtime, workspace resources, Web UI, and ripgrep needed for offline operation. The archive SHALL also contain its platform's installation script beside the executable.

#### Scenario: Run a copied executable

- **WHEN** a user extracts the executable and moves it to another directory on the same platform
- **THEN** the executable reports its version and can initialize a workspace, search local content, and start its Web UI

### Requirement: CLI subprocesses use the distributed executable

MCP queries and supervised extraction Workers SHALL work when the CLI is distributed as a single executable.

#### Scenario: Call an MCP tool from a standalone release

- **WHEN** an MCP client starts the executable and calls a read-only query
- **THEN** the query returns the standard JSON result using the executable's bundled runtime

### Requirement: Offline command placement

The shell and PowerShell installers SHALL install, check, and remove the extracted executable using the same flags.

#### Scenario: Use the installed command from another directory

- **WHEN** the user extracts the platform archive and runs its installer
- **THEN** the installer copies it into a versioned user directory and creates a command in the configured executable directory
