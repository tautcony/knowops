# Design

## Context

See `proposal.md` for motivation and scope. Stage 2 (`doc/08`) executes **after** Stage 1 (`refactor-ingest-and-relation-sot`, `doc/07`) is merged, building directly on Stage 1's clean `BaseParser` pipeline, `SyncStateStore`, read-only `index`, `graph_edges`/`graph_evidence`, and shared `query_docs_meta`.

Stage 2 completes the remaining cleanup across three sub-batches:
- **Sub-batch 2.1**: Single extraction storage (`extraction.md` + `extraction.json` + `candidate.validated.json`), 4-tier `graph_edges` base-only reference selection, clean reference-only staleness without nested SQLite.
- **Sub-batch 2.2**: Unified Core extraction & sync queues (deleting `web/extraction_store.py`, `pi_adapter.py`, `kb/sources/sync-jobs.json`) and shared adapter/worker execution & telemetry primitives.
- **Sub-batch 2.3**: Automatic `governance.machine_body_hash` conflict detection, removal of `lock_human_edits` and `include_needs_review`, tag/meta contract cleanup (`llm_tags` single structure, drop `tag_type` and `doc_tags.is_curated`), `tags.py` split, and thin Web routers (one consolidated `meta.schema.json` upgrade + `kb-cli index --rebuild`).

## Goals / Non-Goals

**Goals:**
- One extraction artifact representation (`extraction.md`/`extraction.json`/`candidate.validated.json`) and one canonical `last_applied` schema (`job_id`, `profile_id`, `profile_version`, `base_fingerprint`, `output_hash`, `applied_at`, `references`), where `recover_published_extraction` verifies `last_applied.job_id == job.job_id` and reads `meta.governance.revision` without `base_revision`.
- Zero nested SQLite connections inside `run_index` and zero silent fingerprint adoption on legacy snapshots.
- One SQLite-backed queue layer in `core/` for both extraction jobs (`core/extraction/queue.py`) and sync jobs (`core/pipeline/sync_queue.py`), and shared subprocess/repair/event primitives across all adapters and local/remote workers.
- Automatic body conflict detection via `governance.machine_body_hash` with immutable `source.content_hash`, clean namespaced tags without `tag_type`/`is_curated`/`llm_tag_details`, and thin `web/*_api.py` routers.

**Non-Goals:**
- Re-implementing Stage 1's parser/routing/relation/graph-view refactors (assumed already landed).
- Changing the multi-workspace deployment model or introducing multi-user RBAC.

## Decisions

### 1. Standalone Extraction Only + Explicit Inline-Marker Cleanup Helper
- **Choice**: Delete `ENH_START`/`ENH_END`, `EXTRACTMENT_START`/`EXTRACTMENT_END`, `strip_extraction_section`, Web inline re-injection in `docs_api.py`, `candidate.md`/`candidate_path` fallbacks, and Markdown candidate regex re-parsing. Provide an explicit idempotent helper (`kb-cli migrate-inline-extractions [--dry-run]`) to strip any legacy inline blocks from pre-v1.1 `doc.md` files without touching `index`.
- **Alternative**: Keep stripping inline markers on every read/write. Rejected because `docs_api.py` was actively re-injecting them while `publication.py` was stripping them.

### 2. 4-Tier `graph_edges` Auto Selection & Base-Only Frozen References
- **Choice**: Auto reference selection queries `graph_edges` (`effective_state == "active"`, non-`deprecated` endpoints) in 4 priority tiers (`metadata`/`markdown` → resolved `codegraph` → `extraction` → `inferred`/shared entities ≥ 4 chars) and freezes only redacted base `doc.md` (max 5 docs, 256 KiB). Neighbor `extraction.md` is never concatenated. On `GRAPH_PROJECTION_PENDING` or `EDGE_REVIEWS_CORRUPT`, auto mode records `index_unavailable` and proceeds with the primary document.
- **Alternative**: Keep concatenating neighbor `extraction.md` and tracking `extraction_output_hash`. Rejected because derivative-on-derivative dependencies cause cascade staleness storms and compound hallucinations.

### 3. Reference-Only Staleness With Injected Index Context
- **Choice**: `compute_llm_processing_state` checks only `base_fingerprint`, `output_hash`, and recorded `last_applied.references` (removing 3-tier fallbacks, `cascade_depth`, `applied_at`, and unreferenced-neighbor propagation). `applied_references_stale` accepts an optional `conn` or `doc_dir_map` from `run_index` instead of opening a nested read-only SQLite connection inside `BEGIN IMMEDIATE`. Remove `REFERENCE_MODE_LEGACY`; snapshots missing `base_fingerprint` fail validation.

### 4. Delete `web/extraction_store.py` & Unify Sync Jobs in `.kb-cli/jobs.sqlite`
- **Choice**: Move batch submission, `expected_revision`, idempotency, retry, and worker summary into `core/extraction/queue.py` (`enh-<hex>`, `"acp"` default, `.agents/skills`). Extract `core/pipeline/sync_queue.py` storing both parent sync jobs and `sync_chunk_jobs` in `.kb-cli/jobs.sqlite`. On first initialization, if `kb/sources/sync-jobs.json` exists, `sync_queue.py` imports historical parent jobs (preserving events and chunk links; any leftover `queued`/`running` parent jobs transition to `failed` with a clear recovery message, matching prior restart semantics) into SQLite and removes `sync-jobs.json`. Delete `pi_adapter.py` and share `run_subprocess_with_heartbeat`, `run_with_repair_loop`, and `AgentEventRecorder` across `agent_adapter`, `icode_adapter`, `acp_client`, and local/remote workers.

### 5. `governance.machine_body_hash` Automatic Conflict Detection (Including `action="custom"`)
- **Choice**: Persist `governance.machine_body_hash` (SHA-256 of normalized machine-committed `doc.md`) on initial ingest, clean upstream overwrite, and `--accept-proposed`. Human edits via `core/pipeline/doc_edit.py` (`PUT /api/docs/{doc_id}`) never modify `source.content_hash` or `machine_body_hash`. On Web `action="custom"` merge, `doc.md` stores the user's merged text, `source.content_hash` updates to the proposed upstream hash, and `governance.machine_body_hash` is set to the SHA-256 of the upstream `doc.md.proposed` body (so `sha256(doc.md) != machine_body_hash` whenever custom edits diverge from upstream, guaranteeing subsequent upstream updates still trigger `.proposed`). Upstream sync compares `sha256(doc.md)` to `machine_body_hash`: equal → overwrite directly; unequal → generate `.proposed`. Pre-upgrade docs lacking `machine_body_hash` fall back read-only to legacy `lock_human_edits` once until next machine commit or merge.
- **Alternative**: Keep `lock_human_edits` hidden in UI and auto-set it on save. Rejected because hash comparison directly measures actual divergence and automatically resets when a human accepts proposed content.

### 6. Consolidated Metadata/Tag Contract Upgrade & Thin Web Layer
- **Choice**: Sub-batches 2.3a and 2.3b share one consolidated `meta.schema.json` + `index_schema.sql` upgrade across all 3 contract copies (`kb_cli/resources/contracts/`, `rules/`, `doc/contracts/`): remove `tag_type`, `doc_tags.is_curated`, `llm_tag_details`, `lock_human_edits` (required), and `include_needs_review` across CLI, Web, MCP, and `kb-cli.yaml`; merge `llm_tags` into one structured array `[{tag, confidence, reason}]` (with read-compat normalization that merges legacy string `llm_tags` + `llm_tag_details` in memory so `kb-cli index --rebuild` works immediately on existing workspaces); replace `config.py` silent deep-merge of `taxonomy.yaml` with explicit `kb-cli validate` / `kb-cli init` checks reporting missing required tag taxonomy sections; stop rich parsers from emitting unprefixed format tags; split `tags.py` into `core/tags.py`, `core/search/query.py` (`tag_facets`), and `core/pipeline/retag.py`; move `update_doc`, custom `.proposed` merge, and validation report aggregation into `core/pipeline/`; remove manual `try/except KBError` wrappers across `web/*_api.py` (including re-verifying Stage 1's `graph_api.py` thinness) and duplicate `id`/`type` keys on `GET /api/sources`.

## Risks / Trade-offs

- **[Pre-v1.1 workspaces with inline extraction markers in `doc.md`]** → Provide explicit `kb-cli migrate-inline-extractions [--dry-run]` before Sub-batch 2.1 cutover so legacy inline blocks are cleanly removed once.
- **[Old `last_applied` records lacking canonical `base_fingerprint` / `output_hash`]** → Marked `stale` deterministically so the next extraction run refreshes them to the canonical schema without risking silent stale reads.
- **[Consolidated schema upgrade in Sub-batch 2.3]** → `open_index_db()` detects legacy `tag_type` / `is_curated` columns and prompts a single `kb-cli index --rebuild`; `meta.py` / `doc_edit.py` tolerate reading legacy `llm_tags` string lists and write the new structured format on next update.

## Migration Plan

1. **Sub-batch 2.1**: Optionally run `kb-cli migrate-inline-extractions --dry-run` / apply on pre-v1.1 workspaces, then switch extraction storage, 4-tier `graph_edges` selection, and reference-only staleness.
2. **Sub-batch 2.2**: Cut over Web extraction/sync endpoints to `core/extraction/queue.py` and `core/pipeline/sync_queue.py`; remove `web/extraction_store.py`, `pi_adapter.py`, and `kb/sources/sync-jobs.json`.
3. **Sub-batch 2.3**: Upgrade `meta.schema.json`, `taxonomy.yaml`, and `index_schema.sql` across all 3 contract copies, land `machine_body_hash` + tag/Web cleanup, and run `kb-cli index --rebuild`.
