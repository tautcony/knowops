# governance-pipeline Specification

## Purpose

Provides deterministic ingestion, redaction, normalization, metadata extraction, human-lock isolation, merge conflict resolution, and review status governance.

## Requirements

### Requirement: Deterministic Ingest and Pre-Persistence Redaction
The system SHALL dispatch queued files by `category` and `scenario` during `kb-cli ingest` using registered `BaseParser` implementations routed via `rules/taxonomy.yaml`, and SHALL apply deterministic sensitive-data redaction (`<REDACTED:TYPE>`) at a single ingest boundary before persisting any staged or committed output, recording the typed `redacted_count`.

#### Scenario: Sensitive credentials in config or log are redacted
- **WHEN** `kb-cli ingest` processes a `config_files`, `env_vars`, or `log` file containing passwords, tokens, or private keys
- **THEN** those values are replaced with `<REDACTED:TYPE>` markers at the single ingest boundary before normalization and persistence

### Requirement: Deterministic Normalization and Metadata Extraction
The system SHALL generate standardized `doc.md` (single H1 matching `title`, non-skipping `##`/`###` headings, fenced code language tags resolved from parser declarations) via `kb-cli normalize` strictly within staging without mutating `kb/docs/`, and deterministic `doc.meta.json` (`sections` line ranges, `content_hash`, `source`, `governance`) via `kb-cli meta`, computing `pipeline_version` from the bundled `meta.schema.json` and never overwriting existing `curated` fields or human `relations[]`.

#### Scenario: Rerunning meta preserves curated annotations
- **WHEN** `kb-cli meta --doc <doc_id>` refreshes machine-generated `sections` and `summary` on a document with `curated.notes` and `curated.extra_tags`
- **THEN** `curated` fields remain completely unchanged

#### Scenario: Rerunning meta preserves human relations
- **WHEN** `kb-cli meta --doc <doc_id>` refreshes machine-generated metadata on a document with human `relations[]`
- **THEN** existing human `relations[]` remain completely unchanged

### Requirement: Human-Lock Isolation and Merge Workflow
The system SHALL replace the explicit `lock_human_edits` toggle with automatic conflict detection based on `governance.machine_body_hash` (the SHA-256 of the last machine-committed `doc.md`) while keeping `source.content_hash` immutable on human edits: upstream changes SHALL overwrite directly and refresh `machine_body_hash` when `sha256(doc.md) == machine_body_hash`, SHALL write `doc.md.proposed` and `doc.meta.proposed.json` when `sha256(doc.md) != machine_body_hash` (falling back read-only to legacy `lock_human_edits` only for pre-upgrade docs lacking `machine_body_hash`), and SHALL resolve conflicts via `kb-cli merge <doc_id> [--diff | --accept-proposed | --keep-human]` or Web merge delegating to `core/pipeline/merge_review.py`.

#### Scenario: Upstream update on human-locked document
- **WHEN** an upstream source change arrives for a document whose committed `doc.md` differs from `governance.machine_body_hash`
- **THEN** `doc.md` and published metadata in `doc.meta.json` are not overwritten, `doc.md.proposed` and `doc.meta.proposed.json` are written, `governance.revision` increments by 1, and `kb-cli pipeline run` exits with code `3` if conflicts remain

#### Scenario: Upstream update on unedited document overwrites directly
- **WHEN** an upstream source change arrives for a document whose `sha256(doc.md)` equals `governance.machine_body_hash`
- **THEN** `doc.md` is overwritten with the new machine output, `source.content_hash` and `governance.machine_body_hash` are updated, and no `.proposed` files are created

#### Scenario: Human Web edit preserves source.content_hash and activates conflict protection
- **WHEN** a user edits and saves `doc.md` via `core/pipeline/doc_edit.py` (`PUT /api/docs/{doc_id}`)
- **THEN** `doc.md` is updated, `governance.revision` increments by 1, `source.content_hash` and `governance.machine_body_hash` remain unchanged, and the next upstream change automatically produces `.proposed`

#### Scenario: Accepting proposed update resets baseline and preserves relations
- **WHEN** the user runs `kb-cli merge <doc_id> --accept-proposed` (or Web merge)
- **THEN** `doc.md` is replaced with the proposed body, `governance.machine_body_hash` and `source.content_hash` update to the accepted baseline, and latest committed `relations[]`, `curated`, and `llm_tags` are preserved

#### Scenario: Accepting proposed update preserves post-staging relation edits
- **WHEN** a user adds or edits a human relation on a locked document after `.proposed` was generated and then runs `kb-cli merge <doc_id> --accept-proposed`
- **THEN** the merged `doc.meta.json` retains the latest committed `relations[]` rather than reverting to the stale `.proposed` relations

#### Scenario: Custom merge sets machine_body_hash to upstream proposed body
- **WHEN** a user submits a custom merged Markdown body via `POST /api/docs/{doc_id}/merge` (`action="custom"`)
- **THEN** `doc.md` saves the custom body, `source.content_hash` updates to the merged proposed upstream hash, `governance.machine_body_hash` is set to the SHA-256 of the upstream `doc.md.proposed` body (so `sha256(doc.md) != machine_body_hash` whenever custom edits differ from upstream), `.proposed*` files are removed, `governance.revision` increments by 1, and the next upstream change triggers `.proposed` instead of overwriting the custom merge

#### Scenario: Rejecting proposed update with keep-human
- **WHEN** the user runs `kb-cli merge <doc_id> --keep-human`
- **THEN** `.proposed*` files are deleted, `governance.revision` increments by 1, `governance.machine_body_hash` remains at the previous machine baseline, and the ignored upstream hash/commit is recorded in `sources/sync-state.json` so re-syncing the same input does not regenerate `.proposed`

### Requirement: Review Status and Needs-Review Flagging
The system SHALL mark `governance.update_state` as `needs_review` when an unlocked `published` document receives substantive content updates, and allow status/lock/owner/note updates via `kb-cli review <doc_id>`.

#### Scenario: Unlocked published document updated
- **WHEN** a `published` document with `lock_human_edits: false` is updated with new content
- **THEN** `doc.md` is updated, `governance.revision` increments by 1, and `governance.update_state` becomes `needs_review`

### Requirement: Unified Batch Orchestration and Consistent Validation Reporting
The system SHALL execute single-batch, local-chunked, and worker-chunked governance pipelines through a unified batch processing contract and SHALL aggregate validation reports (`violations`, `violation_count`, `checked_docs`, `passed`) consistently across chunked and non-chunked runs.

#### Scenario: Chunked pipeline run reports accurate validation metrics
- **WHEN** `kb-cli pipeline run` executes in chunked or worker mode across multiple documents including a document with a validation violation
- **THEN** the merged `validate` report includes the actual `violations`, `violation_count`, `checked_docs`, and `passed: false` matching non-chunked execution
