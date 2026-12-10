# source-sync Specification

## Purpose

Synchronizes Git repositories and local directories incrementally into the knowledge base queue with dual-watermark tracking and failure isolation.

## Requirements

### Requirement: Git Repository Bootstrap and Incremental Diff
The system SHALL clone missing Git repositories into `sources/git/<repo_id>` (using `git sparse-checkout` when `sparse_paths` is configured) and perform read-only `git fetch` plus `git diff -M --name-status` against `processed_commit_sha` during `kb-cli sync`.

#### Scenario: Initial Git clone with sparse paths
- **WHEN** `kb-cli sync --repo core-backend-git` runs for the first time and `sparse_paths` is configured
- **THEN** the repository is cloned into `sources/git/core-backend-git` with sparse checkout enabled and matching files queued as `pending`

#### Scenario: Incremental Git sync with added, modified, and deleted files
- **WHEN** `kb-cli sync --repo core-backend-git` detects new commits since `processed_commit_sha`
- **THEN** `A` and `M` files matching `path_mappings` are queued as `pending`, and `D` files mark corresponding existing documents as `deprecated`

### Requirement: Local Directory Hash Scanning
The system SHALL scan `local_dir` and `upload` sources configured in `sources/registry.yaml`, preserve each source's true `source_type` in sync reports, compute SHA-256 content hashes, and queue added, modified, rule-version-changed (`pipeline_version`), or removed files in `sources/sync-state.json`, with `--full` bypassing `(content_hash, pipeline_version)` skipping.

#### Scenario: Idempotent rescan of unchanged local Markdown directory
- **WHEN** `kb-cli sync --source local-docs` runs twice without file changes, `pipeline_version` changes, or pending/failed tasks
- **THEN** the second run queues zero new tasks and preserves existing `doc_id` and `revision`

#### Scenario: Pipeline version change requeues unchanged source file
- **WHEN** a source file's raw bytes are unchanged but `pipeline_version` changes for its scenario
- **THEN** incremental `kb-cli sync` queues the file as `pending` without requiring `--full`, and `upload` sources report `source_type: "upload"`

#### Scenario: Full sync bypasses content hash and pipeline version skip
- **WHEN** `kb-cli sync --source local-docs --full` runs on unchanged files with unchanged `pipeline_version`
- **THEN** all matched source files are queued as `pending` for full reprocessing while preserving existing `doc_id`s

### Requirement: Dual-Watermark State and Recovery Priority
The system SHALL persist `fetched_commit_sha`, `processed_commit_sha`, and structured `SourceFileRecord` entries containing nested `units` (`ProducedDocRecord` for single or split child outputs) with per-record states (`pending`, `committing`, `done`, `failed`, `unsupported`, `deleted`) in `sources/sync-state.json`, automatically converting legacy flat `items` on load and prioritizing recovery of incomplete (`pending`, `committing`, `failed`) records over `(content_hash, pipeline_version)` skipping.

#### Scenario: Unsupported file format does not block watermark
- **WHEN** `kb-cli sync` encounters a file whose extension is not routed by `rules/taxonomy.yaml` and the parser registry
- **THEN** the file is recorded under `unsupported` in `reports/sync-report.json` and does not block `processed_commit_sha` advancement

#### Scenario: Failed item blocks watermark and retries on rerun
- **WHEN** a queued file fails during pipeline execution
- **THEN** `processed_commit_sha` is not advanced past the failed commit, and the next `pipeline run` skips `done` files whose `(content_hash, pipeline_version)` are unchanged and retries only unfinished files

#### Scenario: Legacy flat sync-state items convert cleanly to nested records
- **WHEN** `SyncStateStore` loads a pre-upgrade `sync-state.json` containing flat `items` with `is_split_parent` and `parent_source_key` entries
- **THEN** parent files and child units are converted in memory into nested `SourceFileRecord.units` preserving all existing `doc_id`s and statuses, and saved in the nested schema on the next write

#### Scenario: Interrupted committing record recovers before hash skip
- **WHEN** a previous run crashed leaving a `SourceFileRecord` or child `ProducedDocRecord` in `committing` state with unchanged `content_hash`
- **THEN** the next `kb-cli pipeline run` prioritizes recovery of that record instead of skipping it

#### Scenario: Removed split unit transitions to deleted and deprecates doc
- **WHEN** a sheet or section is removed from a previously split source file and `pipeline run` executes
- **THEN** the removed child unit is marked `deleted` in `SourceFileRecord.units` and its committed document is marked `deprecated`
