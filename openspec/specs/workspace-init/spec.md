# workspace-init Specification

## Purpose

Initializes knowledge base workspaces, manages source registry definitions, and enforces the unified CLI JSON envelope and exit code contract.

## Requirements

### Requirement: Workspace Directory and Config Initialization
The system SHALL initialize a standard knowledge base workspace via `kb-cli init [--dir <path>]`, creating `sources/`, `kb/docs/`, `kb/index/`, `rules/`, `reports/`, `kb-cli.yaml`, and `.gitignore` without overwriting existing user data unless explicitly requested.

#### Scenario: Fresh workspace initialization
- **WHEN** the user runs `kb-cli init --dir /tmp/test-kb` on an empty directory
- **THEN** the CLI creates `sources/registry.yaml`, `kb/docs/`, `kb/index/`, `rules/meta.schema.json`, `rules/taxonomy.yaml`, `rules/templates/`, `reports/`, `kb-cli.yaml`, and `.gitignore`
- **AND** `.gitignore` excludes `sources/git/`, `sources/files/`, `sources/archive/`, `sources/sync-state.json`, `kb/index/`, `kb/docs/**/*.proposed`, `kb/docs/**/*.proposed.json`, `reports/`, `.kb-cli.lock`, and `.env*`

#### Scenario: Re-running init on an existing workspace
- **WHEN** the user runs `kb-cli init` in a directory that already contains `kb-cli.yaml` and `sources/registry.yaml`
- **THEN** existing configuration and knowledge files are preserved intact and missing directories are created

### Requirement: Source Registry Management
The system SHALL manage data source definitions in `sources/registry.yaml` via `kb-cli source list`, `kb-cli source add`, and `kb-cli source status`, supporting `git` and `local_dir` source types without storing plaintext credentials.

#### Scenario: Add a git and local_dir source
- **WHEN** the user runs `kb-cli source add --id core-git --type git --url <repo_url> --branch main`
- **THEN** the source entry is appended to `sources/registry.yaml` with `source_type: git` and no plaintext secret fields

#### Scenario: Query source sync status
- **WHEN** the user runs `kb-cli source status --json`
- **THEN** the CLI outputs JSON containing each registered source's `fetched_commit_sha`, `processed_commit_sha`, pending count, failed count, and unsupported count

### Requirement: Unified CLI Envelope and Exit Codes
The system SHALL expose `kb-cli [--root <workspace_path>] [--json]` returning a standardized JSON envelope (`ok`, `command`, `generation_id`, `degraded_sources`, `data`, `warnings`, `errors`) when `--json` is set, and exit codes `0` (success), `1` (parameter/runtime error), `2` (validation gate failure), and `3` (human-lock merge conflict).

#### Scenario: JSON output on successful command
- **WHEN** any subcommand is invoked with `--json` and succeeds
- **THEN** stdout contains valid JSON with `ok: true`, `command`, `generation_id`, `degraded_sources`, `data`, `warnings`, and `errors: []`, and exit code is `0`

#### Scenario: Invalid workspace or missing config
- **WHEN** `kb-cli` is invoked with `--root` pointing to a non-initialized directory
- **THEN** the CLI exits with code `1` and reports a structured error in `--json` mode
