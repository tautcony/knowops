# multisource-sync-advanced Specification

## Purpose

Extends source synchronization with Git ref snapshots, rename tracking, non-Git key normalization/conflict detection, explicit document replacement, and extensible taxonomy/format routing.

## Requirements

### Requirement: Git Ref Snapshot and Full Rescan
The system SHALL support `kb-cli sync --repo <id> --ref <tag|sha>` as an isolated read-only snapshot without modifying the default branch watermark in `sources/sync-state.json`, and `kb-cli sync --repo <id> --full` for full repository rescanning.

#### Scenario: Syncing a release tag snapshot
- **WHEN** `kb-cli sync --repo core-backend-git --ref v2.1.0` runs
- **THEN** files at `v2.1.0` are scanned without altering `processed_commit_sha` for the default `main` branch

### Requirement: Git Rename Tracking
The system SHALL detect Git `R` (rename) entries from `git diff -M --name-status` and update `source.git.file_path` and `source.source_key` on the existing `doc.meta.json` while preserving `doc_id` and `curated` fields.

#### Scenario: Renamed Java file preserves doc_id
- **WHEN** `OldService.java` is renamed to `NewService.java` in Git and `kb-cli sync` runs
- **THEN** the existing document retains its `doc_id` and `curated` section, with `source.git.file_path` and `source_key` updated

### Requirement: Non-Git Version Suffix Normalization and Conflict Detection
The system SHALL strip version/date suffixes configured in `rules/taxonomy.yaml` (`source_key_normalize_patterns`) when computing `source_key` for non-Git files, and enforce `source_key_conflict_policy` (`error` by default).

#### Scenario: Two versioned files collide on normalized source_key
- **WHEN** a local directory contains both `api_v1.2.md` and `api_v1.3.md` normalizing to the same `source_key` under `source_key_conflict_policy: error`
- **THEN** `kb-cli sync` aborts with an explicit conflict error instructing manual cleanup or `kb-cli update`

### Requirement: Explicit Document Replacement and Archival
The system SHALL provide `kb-cli update <doc_id> --file <new_file> [--force]` to explicitly bind a new source file to an existing `doc_id`, archiving the prior raw file to `sources/archive/<doc_id>/<timestamp>_<filename>` and respecting `lock_human_edits`.

#### Scenario: Updating a document with explicit file replacement
- **WHEN** the user runs `kb-cli update api-online-pay --file /tmp/api_v2.md`
- **THEN** the previous raw source is archived under `sources/archive/api-online-pay/`, the new file is ingested under `api-online-pay`, and human-lock rules apply if locked

### Requirement: Extensible Taxonomy, Format Routing, and Rule-Upgrade Rescan
The system SHALL validate `category/scenario` against workspace `rules/taxonomy.yaml` (using `taxonomy_code` format in `meta.schema.json`), route files by `parsers[].formats`, support `kb-cli ingest --type <category/scenario>` for direct paths, and compute `pipeline_version` from matched parser, template, and deterministic rules so `kb-cli pipeline run --full` reprocesses unchanged raw files when rules change.

#### Scenario: Custom knowledge type routes by file format and migrates index schema
- **WHEN** a workspace defines a custom `category/scenario` in `rules/taxonomy.yaml` with `parsers` format mappings and runs `kb-cli index` on an existing SQLite index
- **THEN** `docs_meta` migrates `llm_processing_state` in a transaction, and `kb-cli ingest` dispatches each file by its extension to the configured parser
