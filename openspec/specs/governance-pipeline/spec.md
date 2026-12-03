# governance-pipeline Specification

## Purpose

Provides deterministic ingestion, redaction, normalization, metadata extraction, human-lock isolation, merge conflict resolution, and review status governance.

## Requirements

### Requirement: Deterministic Ingest and Pre-Persistence Redaction
The system SHALL dispatch queued files by `category` and `scenario` during `kb-cli ingest`, parse M0 whitelisted plain-text formats (`.md`, `.txt`, `.java`, `.sql`, `.sh`, `.yaml`, `.yml`, `.json`, `.properties`, `.xml`, `.csv`, `.log`), and apply deterministic sensitive-data redaction (`<REDACTED:TYPE>`) before writing any output to `kb/docs/`.

#### Scenario: Sensitive credentials in config or log are redacted
- **WHEN** `kb-cli ingest` processes a `config_files`, `env_vars`, or `log` file containing passwords, tokens, or private keys
- **THEN** those values are replaced with `<REDACTED:TYPE>` markers before normalization and persistence

### Requirement: Deterministic Normalization and Metadata Extraction
The system SHALL generate standardized `doc.md` (single H1 matching `title`, non-skipping `##`/`###` headings, fenced code language tags) via `kb-cli normalize` and deterministic `doc.meta.json` (`sections` line ranges, `content_hash`, `source`, `governance`) via `kb-cli meta`, while never overwriting existing `curated` fields.

#### Scenario: Rerunning meta preserves curated annotations
- **WHEN** `kb-cli meta --doc <doc_id>` refreshes machine-generated `sections` and `summary` on a document with `curated.notes` and `curated.extra_tags`
- **THEN** `curated` fields remain completely unchanged

### Requirement: Human-Lock Isolation and Merge Workflow
The system SHALL write updated content and metadata to local `doc.md.proposed` and `doc.meta.proposed.json` when `governance.lock_human_edits` is `true`, incrementing `governance.revision` on proposed creation/replacement/cleanup, and resolve conflicts via `kb-cli merge <doc_id> [--diff | --accept-proposed | --keep-human]`.

#### Scenario: Upstream update on human-locked document
- **WHEN** an upstream source change arrives for a document with `lock_human_edits: true`
- **THEN** `doc.md` and published metadata in `doc.meta.json` are not overwritten, `doc.md.proposed` and `doc.meta.proposed.json` are written, `governance.revision` increments by 1, and `kb-cli pipeline run` exits with code `3` if conflicts remain

#### Scenario: Rejecting proposed update with keep-human
- **WHEN** the user runs `kb-cli merge <doc_id> --keep-human`
- **THEN** `.proposed*` files are deleted, `governance.revision` increments by 1, and the ignored upstream hash/commit is recorded in `sources/sync-state.json` so re-syncing the same input does not regenerate `.proposed`

### Requirement: Review Status and Needs-Review Flagging
The system SHALL mark `governance.update_state` as `needs_review` when an unlocked `published` document receives substantive content updates, and allow status/lock/owner/note updates via `kb-cli review <doc_id>`.

#### Scenario: Unlocked published document updated
- **WHEN** a `published` document with `lock_human_edits: false` is updated with new content
- **THEN** `doc.md` is updated, `governance.revision` increments by 1, and `governance.update_state` becomes `needs_review`
