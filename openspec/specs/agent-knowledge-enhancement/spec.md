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

### Requirement: Reference Selection at Extraction Start
For a new extraction job without explicit references, the Worker SHALL select a bounded, deterministic set of related documents from the committed knowledge base after claiming the job and before opening an Agent session. It SHALL use the same selection behavior for jobs submitted through the CLI, Web API, and governance pipeline.

#### Scenario: Evidence becomes available while a job is queued
- **GIVEN** a queued code extraction job with no explicit references
- **WHEN** the only eligible design document, which matches the interface anchor and fits the reference budget, is indexed before input preparation
- **THEN** the Worker selects that document and exposes its selection reason and evidence snapshot in the job
- **AND** the Agent receives the reference in its input manifest before extraction starts

#### Scenario: Explicit references take priority
- **WHEN** the caller supplies `--ref` or a non-empty `reference_doc_ids` list
- **THEN** the supplied references form the job's reference set

#### Scenario: No eligible reference can be selected
- **WHEN** the index returns no sufficiently related document or the selector cannot use the index
- **THEN** the job proceeds with its existing primary inputs and reports the selection outcome

### Requirement: Freeze References for Extraction and Retry
The system SHALL freeze the selected reference bodies and their source identities and base fingerprints before exposing them to the Agent. The evidence manifest SHALL separate document identity from per-job input identifiers. Reference evidence SHALL come from redacted committed source content.

#### Scenario: Retry reuses frozen references
- **GIVEN** an extraction job has frozen its references
- **WHEN** the job is retried after a transient failure or lease expiry
- **THEN** the retry uses the same reference content, IDs, and fingerprints even if the index has changed

#### Scenario: A related document has derivative extraction and proposed edits
- **WHEN** a document is selected as reference evidence
- **THEN** the frozen evidence contains its committed, redacted base body, excluding standalone or inline extraction output and proposed edits

### Requirement: Persist and Revalidate Cited References
The system SHALL record each distinct reference document actually cited in the last applied candidate together with its snapshot base fingerprint. For automatic publication and manual candidate merge, it SHALL verify that those references are still available and match the frozen versions before writing the result.

#### Scenario: Cited evidence changes while the candidate is in flight
- **GIVEN** a validated candidate cites an earlier version of a reference document
- **WHEN** the Worker attempts to publish it or a user attempts to merge it after the reference changes, is deprecated, or is deleted
- **THEN** the job is marked `superseded` with the affected reference identified, and the previously applied result is preserved

#### Scenario: A selected reference is never cited
- **WHEN** the system applies a candidate that cited only a subset of its selected references
- **THEN** only the cited reference documents are stored as provenance dependencies of the applied result

### Requirement: Derive Extraction Freshness from Cited References
The system SHALL include the availability and base fingerprints of recorded cited references when computing `llm_processing_state`. Reference-driven refresh SHALL update the derived state independently of whether pipeline auto-submission is enabled. The flag `--with-llm` SHALL govern automatic job submission by the existing pipeline trigger.

#### Scenario: A reference is edited with pipeline auto-submission disabled
- **GIVEN** a current extraction for document A cites the committed base of document B
- **WHEN** B's changed base is published and indexed without `--with-llm`
- **THEN** A appears as `stale` in the index, catalog and detail view, with A's base revision, previous extraction and governance status preserved
- **AND** that refresh creates no extraction job

#### Scenario: A reference only receives a new extraction result
- **WHEN** reference B's extraction output or metadata revision changes but its committed base fingerprint and availability do not
- **THEN** documents referencing B keep their existing reference freshness

#### Scenario: A stale extraction is visited by a later normal trigger
- **WHEN** a manual submission or an enabled pipeline auto-submission encounters a reference-stale document within its existing scope
- **THEN** the document is eligible for extraction and normal active-job deduplication still applies
- **AND** once a new result is applied, freshness is based on its newly recorded references

#### Scenario: Historical extraction predates reference tracking
- **WHEN** an existing result has no recorded reference provenance
- **THEN** its status uses the existing base and result checks until a new extraction is applied

### Requirement: Shared Extraction Agent Working Directory
The system SHALL use the knowledge base's `kb/` directory as the working directory for local ACP and Pi extraction agents. ACP SHALL use that same directory for session creation, including profile verification. A remote worker SHALL use one stable local `kb/` working directory per server URL.

#### Scenario: Multiple extraction jobs use one workspace
- **WHEN** a worker starts separate jobs for the same knowledge base
- **THEN** the agent invocations share a working directory
- **AND** each invocation and validation repair identifies its own snapshot manifest and candidate path
- **AND** the prompt directs the agent to analyze the primary input together with the references listed in that snapshot

#### Scenario: A remote worker downloads another job
- **WHEN** a worker receives another snapshot from the same server
- **THEN** both invocations use the same worker-local `kb/` working directory
- **AND** the downloaded snapshots and candidate files occupy separate task directories

### Requirement: Consistent Candidate Publication and Index Recovery

Worker publication and candidate approval through CLI or Web SHALL use the same publication procedure. Accepted structured candidates SHALL retain suggestions and provenance. Edited candidates SHALL derive their evidence references from the edited items and validate their citations against the snapshot. Legacy Markdown candidates SHALL remain readable. Index refresh failures after publication SHALL leave a retryable index phase for the same job.

#### Scenario: Index refresh fails after the document is committed

- **WHEN** a worker next claims the job after an index refresh failure
- **THEN** it retries the index refresh without invoking the Agent or incrementing the document revision a second time

### Requirement: Profile-Aware Submission and Versioned Candidate Validation

Submission that skips current results SHALL match the selected profile ID and version. The structural validator SHALL reject unsupported candidate versions and malformed fields. It SHALL retain the implicit version 1.0 for previously unversioned candidates.

#### Scenario: A current result was produced using another profile

- **WHEN** a submit request selects a different profile ID or version
- **THEN** the document remains eligible for extraction

#### Scenario: Explicit base-only reference already has an extraction

- **WHEN** a job cites an explicit reference whose base content has remained unchanged
- **THEN** applying the candidate does not immediately invalidate it on account of the reference's existing derived result
