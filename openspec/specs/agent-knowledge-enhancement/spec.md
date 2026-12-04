# agent-knowledge-enhancement Specification

## Purpose

Manages asynchronous Agent knowledge enhancement profiles, persistent job queues in jobs.sqlite, Pi CLI execution in isolated snapshots, and evidence-validated enhancement section lifecycle.

## Requirements

### Requirement: Enhancement Profiles and Type Bindings
The system SHALL read named enhancement profiles (`prompt`, `skills`, `agent`, `model`, `timeout_sec`, `max_attempts`, `max_concurrency`) from `kb-cli.yaml` and optional `enhancement_profile` bindings from `rules/taxonomy.yaml`, resolving Skills from `skills/enhancement/<skill_id>/SKILL.md` (including `extract-project-knowledge` and `verify-source-evidence`) and snapshotting them with a `profile_version` SHA-256 fingerprint on job submission.

#### Scenario: Resolving explicit profile vs type-bound profile
- **WHEN** `kb-cli enhance submit <doc_id>` is invoked without `--profile`
- **THEN** the system uses the `enhancement_profile` bound to the document's `category/scenario` in `rules/taxonomy.yaml`, or reports `no_profile` if unbound

### Requirement: Persistent Enhancement Job Queue and Worker
The system SHALL persist enhancement jobs in `.kb-cli/jobs.sqlite` (SQLite WAL, independent from `kb/index/index.sqlite`) and job snapshots/candidates in `.kb-cli/enhance/<job_id>/`, exposing `kb-cli enhance submit|list|status|retry|cancel|worker` and `kb-cli pipeline run --with-llm [--profile <id>]`.

#### Scenario: Worker executes Pi adapter in isolated snapshot and handles retries
- **WHEN** `kb-cli enhance worker` claims a `queued` job via lease transaction and invokes the Pi adapter (`pi -p --mode json --no-session --skill ...`) on redacted snapshots
- **THEN** transient failures retry with backoff up to `max_attempts` before marking `failed`, while surviving worker restarts without losing queued jobs

### Requirement: Evidence Validation, Enhancement Section, and Merge/Stale Lifecycle
The system SHALL validate candidate items against snapshot evidence and redaction rules, render `<!-- kb-cli:enhancement:start/end -->` in `doc.md`, record `enhancement.last_applied` in `doc.meta.json`, derive `llm_processing_state` (`not_processed`, `current`, `stale`) in `docs_meta`, and handle `superseded` / `pending_merge` (`kb-cli merge <doc_id> [--job <job_id>]`) on version or lock conflicts.

#### Scenario: Upstream base document update invalidates enhancement
- **WHEN** a new base version of a previously enhanced document is published
- **THEN** the stale Agent enhancement section is removed from `doc.md`, `enhancement.last_applied` is retained for traceability, and `docs_meta.llm_processing_state` becomes `stale`

#### Scenario: Human-locked document produces job candidate for merge
- **WHEN** an enhancement job finishes for a document with `lock_human_edits: true`
- **THEN** the job enters `pending_merge` without overwriting `doc.md`, and `kb-cli merge <doc_id> --job <job_id>` validates `expected_revision` and applies or rejects it cleanly

### Requirement: LLM Tag Suggestion, Snapshot Taxonomy Injection, and Controlled Persistence
The system SHALL inject workspace `tag_taxonomy` and `tag_aliases` into extraction job snapshots, SHALL allow extraction candidates to include document-level `suggested_tags` (array of `{tag, confidence, reason}` or strings) and optional per-item `tags`, SHALL validate and normalize them in `validator.py` (with optional `taxonomy` parameter for backward compatibility) and `verify_candidate.py`, and SHALL persist normalized `llm_tags` (plus tag confidence metadata) into `doc.meta.json` in both `apply_validated_candidate` and Web UI `POST /api/docs/{doc_id}/merge` (`job_id`) without overwriting `curated.extra_tags` or re-adding `curated.excluded_tags`.

#### Scenario: Applying validated extraction with suggested tags via worker or Web UI merge
- **WHEN** an extraction job completes with `suggested_tags` containing `role:ops` and `ops:config` and is applied via `apply_validated_candidate` or merged via `POST /api/docs/{doc_id}/merge`
- **THEN** `doc.meta.json` `llm_tags` is updated with those normalized tags (excluding any in `curated.excluded_tags`), `index.sqlite` is refreshed, and existing `curated.extra_tags` remain untouched

#### Scenario: Preserving llm_tags across upstream proposed document merges
- **WHEN** an upstream `.proposed` document update is merged via `merge_review.py` or `POST /api/docs/{doc_id}/merge`
- **THEN** existing `llm_tags` and `curated` (`extra_tags`, `excluded_tags`) on `doc.meta.json` are preserved
