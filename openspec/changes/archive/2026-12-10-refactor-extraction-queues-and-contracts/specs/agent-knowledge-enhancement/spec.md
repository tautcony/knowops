# Spec Delta

## MODIFIED Requirements

### Requirement: Persistent Enhancement Job Queue and Worker
The system SHALL persist all extraction jobs and sync jobs (both parent sync jobs and `sync_chunk_jobs`) in `.kb-cli/jobs.sqlite` (SQLite WAL, independent from `kb/index/index.sqlite`) through `core` queue modules without a separate Web queue store or `kb/sources/sync-jobs.json`, using unified `enh-<hex>` job IDs, default agent `"acp"`, `.agents/skills` snapshot paths, and shared subprocess/repair/event-recording primitives across all adapters and both local and remote workers.

#### Scenario: Worker executes Pi adapter in isolated snapshot and handles retries
- **WHEN** `kb-cli extract worker` claims a `queued` job via lease transaction and invokes the configured agent adapter on redacted snapshots
- **THEN** transient failures retry with backoff up to `max_attempts` before marking `failed`, while surviving worker restarts without losing queued jobs

#### Scenario: CLI and Web share identical submission and retry semantics
- **WHEN** a job is submitted or retried via CLI (`kb-cli extract submit|retry`) or Web (`POST /api/extraction/jobs`, `POST /api/extraction/jobs/{id}/retry`)
- **THEN** both invoke the same `core/extraction/queue.py` operations, enforce identical `superseded` / `base_fingerprint` retry guards, copy snapshot directories on retry, and produce `enh-<hex>` IDs

#### Scenario: Remote worker emits streaming turn events and token usage
- **WHEN** a remote worker executes a claimed extraction job
- **THEN** it uses the shared event recorder to report turn events and normalized token usage matching local worker telemetry

### Requirement: Evidence Validation, Enhancement Section, and Merge/Stale Lifecycle
The system SHALL validate structured candidates (`candidate.validated.json`) against snapshot evidence and redaction rules, persist published extractions exclusively as standalone `extraction.md` and `extraction.json` without `<!-- kb-cli:extraction:start/end -->` inline markers in `doc.md`, record canonical `extraction.last_applied` (`job_id`, `profile_id`, `profile_version`, `base_fingerprint`, `output_hash`, `applied_at`, `references`) in `doc.meta.json`, derive `llm_processing_state` (`not_processed`, `current`, `stale`) without 3-tier fallbacks, and handle `superseded` / `pending_merge` cleanly.

#### Scenario: Upstream base document update invalidates enhancement
- **WHEN** a new base version of a previously extracted document is published
- **THEN** `doc.md` contains only clean base content without inline markers, `extraction.last_applied` is retained for traceability, and `docs_meta.llm_processing_state` becomes `stale`

#### Scenario: Human-locked document produces job candidate for merge
- **WHEN** an extraction job finishes for a document with an active merge conflict or human edit baseline divergence
- **THEN** the job enters `pending_merge` without overwriting `doc.md`, and `kb-cli merge <doc_id> --job <job_id>` validates `expected_revision` and applies or rejects it cleanly

#### Scenario: Web edit does not re-inject inline extraction markers
- **WHEN** a user edits and saves `doc.md` via `PUT /api/docs/{doc_id}` on a document that has a published `extraction.md`
- **THEN** `doc.md` is saved without injecting `<!-- kb-cli:extraction:start/end -->` markers and standalone `extraction.md` remains untouched

### Requirement: LLM Tag Suggestion, Snapshot Taxonomy Injection, and Controlled Persistence
The system SHALL inject workspace `tag_taxonomy` and `tag_aliases` into extraction job snapshots, SHALL allow extraction candidates to include document-level `suggested_tags` and optional per-item `tags`, SHALL validate and normalize them in `validator.py` and `verify_candidate.py`, and SHALL persist normalized structured `llm_tags` (`[{tag, confidence, reason}]`) into a single `doc.meta.json` `llm_tags` field (removing parallel `llm_tag_details`) without overwriting `curated.extra_tags` or re-adding `curated.excluded_tags`.

#### Scenario: Applying validated extraction with suggested tags via worker or Web UI merge
- **WHEN** an extraction job completes with `suggested_tags` containing `role:ops` and `ops:config` and is applied via `apply_validated_candidate` or merged via `POST /api/docs/{doc_id}/merge`
- **THEN** `doc.meta.json` `llm_tags` is updated with those structured normalized entries (excluding any in `curated.excluded_tags`), `index.sqlite` is refreshed, and existing `curated.extra_tags` remain untouched

#### Scenario: Preserving llm_tags across upstream proposed document merges
- **WHEN** an upstream `.proposed` document update is merged via `merge_review.py` or `POST /api/docs/{doc_id}/merge`
- **THEN** existing structured `llm_tags` and `curated` (`extra_tags`, `excluded_tags`) on `doc.meta.json` are preserved

### Requirement: Reference Selection at Extraction Start
For a new extraction job without explicit references, the Worker SHALL select up to 5 non-`deprecated` documents (256 KiB redacted base body budget) from `graph_edges` (`effective_state="active"`) in 4-tier priority order: (1) `metadata`/`markdown` edges, (2) resolved `codegraph` edges with anchor check, (3) `extraction` edges, (4) `inferred` edges and shared entities (length >= 4 with valid `mentions` on both ends and anchor check). Candidate evidence SHALL be verified before target deduplication and sorted by `(priority ASC, distinct_verified_anchors DESC, doc_id ASC)`. Unusable graph/corrupt exclusions SHALL report `index_unavailable` (distinct from `no_match`) and proceed with primary inputs.

#### Scenario: Evidence becomes available while a job is queued
- **GIVEN** a queued code extraction job with no explicit references
- **WHEN** the only eligible design document, which matches the interface anchor and fits the reference budget, is indexed before input preparation
- **THEN** the Worker selects that document and exposes its selection reason and evidence snapshot in the job
- **AND** the Agent receives the reference in its input manifest before extraction starts

#### Scenario: Explicit references take priority
- **WHEN** the caller supplies `--ref` or a non-empty `reference_doc_ids` list
- **THEN** the supplied references form the job's reference set

#### Scenario: Deterministic multi-source ranking and entity mentions check
- **WHEN** multiple candidate documents match across priorities and anchor counts, including an entity match whose `mentions` edge is excluded on one side
- **THEN** evidence is verified before deduplicating by target, the excluded `mentions` entity path is ignored, and surviving targets are ordered by highest priority, distinct verified anchors descending, and `doc_id` ascending

#### Scenario: No eligible reference can be selected
- **WHEN** the graph index is ready and valid but no candidate meets selection criteria
- **THEN** the job records selection status `no_match` and proceeds with its primary inputs

#### Scenario: Pending projection or corrupt exclusions degrade with index_unavailable
- **WHEN** `graph_projection_state` is pending or `kb/edge-reviews.json` is corrupt during automatic selection
- **THEN** the job records selection status `index_unavailable` (not `no_match`) and proceeds with its primary inputs

### Requirement: Freeze References for Extraction and Retry
The system SHALL freeze only redacted committed base bodies (`doc.md`, never concatenating neighbor `extraction.md`) with their source identities and `base_fingerprint` into `manifest.json` (`reference_mode` in `"auto"` or `"explicit"`, removing `REFERENCE_MODE_LEGACY`). Missing fingerprints in a snapshot SHALL fail validation rather than adopting live disk state.

#### Scenario: Retry reuses frozen references
- **GIVEN** an extraction job has frozen its references
- **WHEN** the job is retried after a transient failure or lease expiry
- **THEN** the retry uses the same reference content, IDs, and fingerprints even if the index has changed

#### Scenario: A related document has derivative extraction and proposed edits
- **WHEN** a document is selected as reference evidence in automatic or explicit mode
- **THEN** the frozen evidence contains only its committed, redacted base `doc.md`, excluding standalone `extraction.md` and proposed edits

#### Scenario: Snapshot entry missing base_fingerprint is rejected
- **WHEN** publication or merge validates a snapshot reference entry lacking `base_fingerprint`
- **THEN** validation fails instead of silently adopting the current committed document's fingerprint

### Requirement: Derive Extraction Freshness from Cited References
The system SHALL compute `llm_processing_state` solely from primary `base_fingerprint`, `output_hash`, and the availability and `base_fingerprint` of recorded cited `references` (removing `cascade_depth`, unreferenced-neighbor propagation, `applied_at` comparison, and `extraction_output_hash` checks), using an injected index connection or path map rather than opening nested SQLite connections.

#### Scenario: A reference is edited with pipeline auto-submission disabled
- **GIVEN** a current extraction for document A cites the committed base of document B
- **WHEN** B's changed base is published and indexed without `--with-llm`
- **THEN** A appears as `stale` in the index, catalog and detail view, with A's base revision, previous extraction and governance status preserved
- **AND** that refresh creates no extraction job

#### Scenario: A reference only receives a new extraction result
- **WHEN** reference B's extraction output or metadata revision changes but its committed base fingerprint and availability do not
- **THEN** documents referencing B keep their existing `current` freshness

#### Scenario: An unreferenced neighbor changes or receives a new extraction
- **WHEN** document C is linked to document A in `graph_edges` but is not in A's `last_applied.references`, and C updates its base or extraction
- **THEN** A's `llm_processing_state` remains unchanged

#### Scenario: A stale extraction is visited by a later normal trigger
- **WHEN** a manual submission or an enabled pipeline auto-submission encounters a reference-stale document within its existing scope
- **THEN** the document is eligible for extraction and normal active-job deduplication still applies
- **AND** once a new result is applied, freshness is based on its newly recorded references

#### Scenario: Historical extraction predates reference tracking
- **WHEN** an existing result lacks canonical `base_fingerprint` or `output_hash`
- **THEN** it is marked `stale` so the next extraction run refreshes it to the canonical schema

### Requirement: Consistent Candidate Publication and Index Recovery
Worker publication and candidate approval through CLI or Web SHALL use the same publication procedure over `candidate.validated.json` only (removing `candidate.md` and `candidate_path` fallbacks). Accepted structured candidates SHALL retain suggestions and provenance. Index refresh failures after publication SHALL leave a retryable index phase for the same job, recovered by matching `last_applied.job_id == job.job_id` and reading `meta.governance.revision` without requiring `base_revision`.

#### Scenario: Index refresh fails after the document is committed
- **WHEN** a worker restarts and next claims the job after a post-commit index refresh failure
- **THEN** it matches `last_applied.job_id`, finishes the index refresh using `meta.governance.revision`, does not invoke the Agent, and does not increment `governance.revision` a second time
