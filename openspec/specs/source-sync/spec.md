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
The system SHALL scan `local_dir` sources configured in `sources/registry.yaml`, compute SHA-256 content hashes, and queue added, modified, or removed files in `sources/sync-state.json`.

#### Scenario: Idempotent rescan of unchanged local Markdown directory
- **WHEN** `kb-cli sync --source local-docs` runs twice without file changes and no pending/failed tasks exist
- **THEN** the second run queues zero new tasks and preserves existing `doc_id` and `revision`

### Requirement: Dual-Watermark State and Recovery Priority
The system SHALL persist `fetched_commit_sha`, `processed_commit_sha`, and per-item states (`pending`, `committing`, `done`, `failed`, `unsupported`) in `sources/sync-state.json`, prioritizing recovery of incomplete items over hash skipping.

#### Scenario: Unsupported file format does not block watermark
- **WHEN** `kb-cli sync` encounters a `.docx` or binary file without an enabled dedicated parser in M0
- **THEN** the file is recorded under `unsupported` in `reports/sync-report.json` and does not block `processed_commit_sha` advancement

#### Scenario: Failed item blocks watermark and retries on rerun
- **WHEN** a queued item fails during pipeline execution
- **THEN** `processed_commit_sha` is not advanced past the failed commit, and the next `pipeline run` skips `done` items and retries only unfinished items
