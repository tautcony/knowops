# Proposal

## Why

After Stage 1 (`refactor-ingest-and-relation-sot`, `doc/07`) cleans the ingest/pipeline foundation and establishes `graph_edges` as the single relation source of truth, three remaining clusters of historical debt still cause drift, bloat, and fragile maintenance:
1. Extraction mixes standalone `extraction.md` with legacy `doc.md` inline markers (re-injected on Web save), keeps 3-tier `last_applied` fallbacks and `REFERENCE_MODE_LEGACY` (which silently adopts live fingerprints), concatenates neighbor `extraction.md`, and opens nested SQLite connections inside `run_index`.
2. `web/extraction_store.py` re-implements extraction queue SQL independently from `core/extraction/queue.py` (drifting on job IDs, retry semantics, default agent `"pi"` vs `"acp"`, and skill snapshot paths), sync jobs split between JSON+threads and SQLite, and 3 adapters duplicate subprocess/repair loops while remote workers lack streaming telemetry.
3. Document conflict protection relies on a manual `lock_human_edits` toggle because Web edits overwrite `source.content_hash`, `include_needs_review` branches clutter every query despite defaulting to `true`, tag contracts carry redundant `tag_type`, `doc_tags.is_curated`, and parallel `llm_tags`/`llm_tag_details` arrays, and `docs_api.py` still embeds core write/merge/validation logic.

This Stage 2 change (`doc/08`) builds directly on Stage 1 to complete the clean target architecture with one consolidated `meta.schema.json` upgrade and one final `kb-cli index --rebuild`.

## What Changes

### Sub-batch 2.1: Single Extraction Storage, Graph-Based Selection & Clean Staleness
- **BREAKING**: Standardize `extraction.md` + `extraction.json` as the sole published extraction artifacts and `candidate.validated.json` as the sole candidate artifact; remove `doc.md` inline markers (`<!-- kb-cli:extraction:start/end -->` and Web re-injection), `candidate.md`/`candidate_path`, and Markdown regex re-parsing. Provide an explicit one-time migration helper to strip legacy inline blocks from old `doc.md` files.
- **BREAKING**: Simplify `last_applied` to canonical keys (`profile_id`, `profile_version`, `base_fingerprint`, `output_hash`, `applied_at`, `references`) and remove 3-tier fallbacks (`profile`, `base_content_hash`, `base_revision`, `startup_prompt`), `REFERENCE_MODE_LEGACY` (missing fingerprints fail validation instead of adopting live state), `cascade_depth`, unreferenced-neighbor staleness propagation, and neighbor `extraction.md` concatenation.
- Route automatic reference selection through Stage 1's `graph_edges` (`active`, non-`deprecated` endpoints) using the 4-tier priority order (base `doc.md` only) with `index_unavailable` degradation when projection is pending or `kb/edge-reviews.json` is corrupt.
- Inject the active index connection or path map into `applied_references_stale` instead of opening nested SQLite connections inside `run_index`.

### Sub-batch 2.2: Unified Core Queues & Deduplicated Agent Adapters
- **BREAKING**: Delete `kb_cli/web/extraction_store.py` and `kb_cli/core/extraction/pi_adapter.py`; consolidate batch submission, `expected_revision`, idempotency, retry, and worker summary into `kb_cli/core/extraction/queue.py` with unified `enh-<hex>` IDs, `"acp"` default agent, dynamic `available_agents`, and `.agents/skills` snapshot paths.
- **BREAKING**: Move parent sync job and `sync_chunk_jobs` persistence into a unified `kb_cli/core/pipeline/sync_queue.py` backed by `.kb-cli/jobs.sqlite`, removing `kb/sources/sync-jobs.json` and ad-hoc Web lock files.
- Extract shared `run_subprocess_with_heartbeat`, `run_with_repair_loop`, and `AgentEventRecorder` primitives reused by all 3 adapters and both local and remote workers.

### Sub-batch 2.3: Automatic Body Conflict Baseline, Tag/Meta Contract Cleanup & Thin Web Layer
- **BREAKING**: Introduce `governance.machine_body_hash` (SHA-256 of last machine-committed `doc.md`), stop Web edits from mutating `source.content_hash`, and remove the explicit `lock_human_edits` toggle: upstream updates overwrite directly when `sha256(doc.md) == machine_body_hash` and automatically generate `.proposed` when human body edits diverge (legacy docs without `machine_body_hash` fall back read-only to old `lock_human_edits` once until next commit/merge).
- **BREAKING**: Remove `include_needs_review` query interception branches across CLI, Web, and MCP (all non-`deprecated` docs are queryable by default; `governance.status`/`update_state` remain secondary metadata).
- **BREAKING**: Stop rich parsers from emitting unprefixed legacy format tags and delete `meta.py`'s dedup hack; merge `llm_tags` + `llm_tag_details` into one structured `llm_tags` array; remove `tag_type` and `doc_tags.is_curated` from `meta.schema.json`, `taxonomy.yaml`, and `index_schema.sql` (syncing all 3 contract copies); remove silent config deep-merge/legacy pop shims; split `core/tags.py` into pure tag logic, `core/search/query.py` (`tag_facets`), and `core/pipeline/retag.py` (`retag_docs`).
- Move remaining core business logic out of `web/` (`update_doc` to `core/pipeline/doc_edit.py`, custom `.proposed` merge to `core/pipeline/merge_review.py`, validation report to `core/pipeline/validate.py`), remove redundant `try/except KBError` wrappers in favor of `web/app.py`, and remove legacy duplicate `id`/`type` keys on `GET /api/sources`.

## Capabilities

### New Capabilities
<!-- None; all changes extend or simplify existing capabilities -->

### Modified Capabilities
- `agent-knowledge-enhancement`: Single extraction storage (`extraction.md`/`extraction.json`/`candidate.validated.json`), 4-tier `graph_edges` base-only reference selection, clean reference-only staleness without nested SQLite or `cascade_depth`, unified Core extraction/sync queues, shared adapter/worker primitives, and structured `llm_tags`.
- `governance-pipeline`: Automatic `governance.machine_body_hash` conflict detection replacing `lock_human_edits`, immutable `source.content_hash` on human edits, and core-owned `update_doc`/merge/validation report workflows.
- `kb-query`: Remove `include_needs_review` query interception branches so all non-`deprecated` documents are queryable by default.
- `tagging-system`: Remove legacy unprefixed parser tags, `tag_type`, `doc_tags.is_curated`, and parallel `llm_tag_details`; remove silent taxonomy deep-merge shims; split `tags.py` into pure tag logic, facet queries, and pipeline retagging.
- `kb-index`: Remove `docs_meta.tag_type` and `doc_tags.is_curated` columns (requires `kb-cli index --rebuild`) and pass index context into staleness checks without nested SQLite connections.
- `web-management-ui`: Remove `web/extraction_store.py`, `kb/sources/sync-jobs.json`, inline extraction marker re-injection, `lock_human_edits` UI controls, `include_needs_review` filters, manual `KBError` wrappers, and duplicate `id`/`type` keys on `/api/sources`.

## Impact

- **Prerequisite**: Must execute after Stage 1 (`refactor-ingest-and-relation-sot`).
- **Core Python modules**: `kb_cli/core/extraction/*`, `kb_cli/core/pipeline/{meta,merge_review,validate,doc_edit,retag,sync_queue}.py`, `kb_cli/core/{tags,config,db}.py`, `kb_cli/core/search/{index,query}.py`, `kb_cli/parsers/docs/*`.
- **Web backend & frontend**: `kb_cli/web/{docs_api,extraction_api,config_api,sync_jobs}.py` (delete `web/extraction_store.py`), `web/src/views/{DocDetailView,CatalogView,JobsView,ConfigView}.vue`.
- **Contracts**: `meta.schema.json`, `taxonomy.yaml`, `index_schema.sql` across `kb_cli/resources/contracts/`, `rules/`, and `doc/contracts/`.
- **Upgrade requirement**: Workspaces upgrading to Sub-batch 2.3 must run `kb-cli index --rebuild` (and optional one-time inline extraction cleanup if pre-v1.1 `doc.md` inline markers exist).
