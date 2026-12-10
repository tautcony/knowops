# Spec Delta

## MODIFIED Requirements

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
The system SHALL write updated content and metadata to local `doc.md.proposed` and `doc.meta.proposed.json` when `governance.lock_human_edits` is `true`, incrementing `governance.revision` on proposed creation/replacement/cleanup, and resolve conflicts via `kb-cli merge <doc_id> [--diff | --accept-proposed | --keep-human]` while carrying forward the latest committed human `relations[]` on `--accept-proposed`.

#### Scenario: Upstream update on human-locked document
- **WHEN** an upstream source change arrives for a document with `lock_human_edits: true`
- **THEN** `doc.md` and published metadata in `doc.meta.json` are not overwritten, `doc.md.proposed` and `doc.meta.proposed.json` are written, `governance.revision` increments by 1, and `kb-cli pipeline run` exits with code `3` if conflicts remain

#### Scenario: Accepting proposed update preserves post-staging relation edits
- **WHEN** a user adds or edits a human relation on a locked document after `.proposed` was generated and then runs `kb-cli merge <doc_id> --accept-proposed`
- **THEN** the merged `doc.meta.json` retains the latest committed `relations[]` rather than reverting to the stale `.proposed` relations

#### Scenario: Rejecting proposed update with keep-human
- **WHEN** the user runs `kb-cli merge <doc_id> --keep-human`
- **THEN** `.proposed*` files are deleted, `governance.revision` increments by 1, and the ignored upstream hash/commit is recorded in `sources/sync-state.json` so re-syncing the same input does not regenerate `.proposed`

## ADDED Requirements

### Requirement: Unified Batch Orchestration and Consistent Validation Reporting
The system SHALL execute single-batch, local-chunked, and worker-chunked governance pipelines through a unified batch processing contract and SHALL aggregate validation reports (`violations`, `violation_count`, `checked_docs`, `passed`) consistently across chunked and non-chunked runs.

#### Scenario: Chunked pipeline run reports accurate validation metrics
- **WHEN** `kb-cli pipeline run` executes in chunked or worker mode across multiple documents including a document with a validation violation
- **THEN** the merged `validate` report includes the actual `violations`, `violation_count`, `checked_docs`, and `passed: false` matching non-chunked execution
