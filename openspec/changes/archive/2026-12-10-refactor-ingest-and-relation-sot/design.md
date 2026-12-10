# Design

## Context

See `proposal.md` for motivation and scope. Stage 1 (`doc/07`) cleans two foundational layers in strict dependency order so that Stage 2 (`doc/08`) can build directly on a clean ingest pipeline and a single-source-of-truth relation graph without rework:

1. **Sub-batch 1.1 (Ingest & Pipeline Foundation)**: `kb_cli/parsers/`, `kb_cli/core/doc_utils.py`, `kb_cli/core/pipeline/{sync,ingest,normalize,meta,validate,update,runner,sources}.py`, `kb_cli/resources/contracts/taxonomy.yaml`.
2. **Sub-batch 1.2 (Relation SOT & Query Consolidation)**: `kb_cli/core/search/{index,knowledge_graph,codegraph,query}.py`, `kb_cli/core/db.py`, `kb_cli/cli.py`, `kb_cli/web/{docs_api,graph_api}.py`, `web/src/views/{DocDetailView,GraphView,ConfigView}.vue`, `kb_cli/resources/contracts/index_schema.sql`.

## Goals / Non-Goals

**Goals:**
- Single parser abstraction (`BaseParser` + `TextBaseParser`), single-point redaction at ingest, and single-source extension/language routing from parser declarations + `taxonomy.yaml`.
- Nested `SourceFileRecord -> units: dict[str, ProducedDocRecord]` in `sync-state.json` behind `SyncStateStore`, `(content_hash, pipeline_version)` skip checks, unified `process_batch()`, accurate chunked validation reporting, and strict `normalize` staging boundaries.
- Strict read-only `index` over `kb/docs/` (inferred edges projected in SQLite as `origin="inferred"`), `doc_relations` table removed, `graph_edges`/`graph_evidence` as the sole relation query store, clean `add/edit/delete` relation write contract with persistent-state idempotent retry, and `core`-backed `query_docs_meta` + `build_graph_view`.

**Non-Goals (explicitly deferred to Stage 2 / `doc/08`):**
- Replacing `lock_human_edits` with `governance.machine_body_hash` or removing `include_needs_review`.
- Removing `doc.md` inline extraction markers, `REFERENCE_MODE_LEGACY`, `last_applied` 3-tier fallbacks, or changing extraction reference selection / staleness rules.
- Deleting `web/extraction_store.py`, `pi_adapter.py`, or unifying sync/extraction queues.
- Tag contract cleanup (`llm_tags` merge, removing `tag_type` / `doc_tags.is_curated`, splitting `tags.py`) or moving `update_doc` out of `docs_api.py`.

## Decisions

### 1. Unified `BaseParser` + Single-Point Ingest Redaction
- **Choice**: Remove `ParseResult` and `TextFunctionParserAdapter`. Code and plain-text parsers inherit `TextBaseParser(BaseParser)` which reads text and returns `list[ParsedUnit]`. `ParsedUnit` replaces overloaded `markdown_body`/`body_format` with `content`, `content_kind: Literal["markdown", "plain_text", "code_source"]`, and typed `redacted_count: int = 0`. Redaction executes once in `ingest._dispatch_units()` over each unit's `content`, `title`, `summary`, and text assets.
- **Alternative**: Keep `TextFunctionParserAdapter` and move redaction into each parser. Rejected because dual paradigms already caused double-redaction and dead `extra["redacted_count"]` conventions.

### 2. Parser-Owned Extensions + Single `parsers:[]` Routing Schema
- **Choice**: Each `BaseParser` declares `supported_extensions` and optional `extension_languages`. `taxonomy.yaml` uses only `parsers: [{formats, parser}]` (or parser name inheriting `supported_extensions`). `doc_utils.py` removes `ALLOWED_PLAIN_EXTENSIONS` / `ALLOWED_RICH_EXTENSIONS` short-circuits, and `normalize.py` resolves fence languages from the parser registry instead of `_EXT_LANG_MAP`.
- **Alternative**: Keep `doc_utils.py` allowlists in sync via tests. Rejected because 4-way duplication is the root cause of format-extension drift.

### 3. Nested `SourceFileRecord` / `ProducedDocRecord` in `sync-state.json`
- **Choice**: Replace flat `items` + 5 split flags (`is_split_parent`, `parent_source_key`, `deprecation_pending`, `reactivate`, `::` key parsing) with `files[source_key] = SourceFileRecord(..., units: dict[str, ProducedDocRecord])` wrapped by `SyncStateStore`. Both parent file (`sync`) and child unit (`ingest`) skip only when `(content_hash, pipeline_version)` are unchanged; `compute_pipeline_version` hashes the bundled `meta.schema.json`.
- **Alternative**: Keep flat `items` and add `pipeline_version` checks. Rejected because every loop across `sync`, `ingest`, and `runner` must keep remembering to filter parent vs child keys.

### 4. Unified `process_batch()` & Strict `normalize` Staging Boundary
- **Choice**: Collapse local-chunk, worker-chunk, and single-batch execution into one `process_batch()` unit (non-chunked = 1 batch), fixing `_merge_chunk_reports` to aggregate `violations`, `violation_count`, `checked_docs`, and `passed`. `normalize_items(reprocess=True)` emits normalized content into staging and delegates validation, lock handling, and `.proposed` writes to `meta`. `ingest_items` accepts an explicit `SourceOrigin` so `update.py` never patches `ingested.json` post-hoc. Extract `core/io_utils.py` (atomic writes) and `parsers/common.py` (Markdown tables/slugs).

### 5. Derived `origin="inferred"` Projection & Dropping `doc_relations`
- **Choice**: Remove `materialize_draft_relations` write-back to `doc.meta.json`. Refactor `project_graph_in_tx` into named evidence-extraction functions and add an `inferred` evidence extractor (symbol mentions + shared entities) writing directly to `graph_edges`/`graph_evidence`. Drop `doc_relations` from `index_schema.sql` and route all consumers (`search --related-to`, `expand`, `graph`, `codegraph`, DocDetail, GraphView) through `graph_edges`.
- **Alternative**: Keep `doc_relations` alongside `graph_edges` and add exclusion flags for historical `metadata` edges. Rejected because index write-back violates read-only `kb/docs/` and forces tombstones even for pure human edges.

### 6. Clean `add / edit / delete` Relation Semantics & Persistent-State Idempotency
- **Choice**: `POST /api/knowledge/edges` accepts only `add`, `edit`, and `delete`; legacy actions (`confirm`, `withdraw`, `reject`, `restore`), `/api/docs/{doc_id}/relations`, `graph.allow_draft_unlock`, and `--review-state` are removed.
  - Pure human edge (`origins == ["metadata"]`): remove from `doc.meta.json.relations[]` (`revision + 1`), do not write `kb/edge-reviews.json`.
  - Mixed edge (`"metadata" in origins` and machine origins exist): write `rejected` to `kb/edge-reviews.json` first, then remove from `doc.meta.json.relations[]` (`revision + 1`).
  - Pure machine edge: write `rejected` to `kb/edge-reviews.json` only (document `revision` unchanged).
  - Retrying `delete` checks persisted files directly: if exclusion is missing (for machine-backed edges) or `relations[]` still contains the entry, complete the remaining write; if both are already clean, return `200` idempotently; return `404` only if `edge_id` exists in neither `graph_edges` nor `kb/edge-reviews.json`.
- **Alternative**: Soft-exclude all edges in `kb/edge-reviews.json` and keep `relations[]` intact. Rejected by user because deleted manual edges must be physically clean without tombstones or restore UI.

### 7. Endpoint Visibility, `GRAPH_PROJECTION_PENDING`, and Core-Backed Queries
- **Choice**: Separate edge validity (`effective_state == "active"`) from endpoint availability (`docs_meta.status != "deprecated"`). Default retrieval queries (`search --related-to`, `expand`, DocDetail, GraphView, `codegraph`) enforce both. When `graph_projection_state` is pending, relation-dependent queries (including `codegraph` resolved edges) fail with `GRAPH_PROJECTION_PENDING` without runtime JSON fallback; `GET /api/docs/{doc_id}` degrades locally by returning body/meta + empty `relations` + `relations_status: "projection_pending"`. Extract shared `query_docs_meta` in `core/search/query.py` and `build_graph_view` (SQL node-set filtered) in `core/search/knowledge_graph.py`; `search_docs` trusts indexed `docs_meta.llm_processing_state`.

## Risks / Trade-offs

- **[Breaking `sync-state.json` schema]** → `SyncStateStore.load()` detects legacy flat `items` on first load and converts them in-memory into `SourceFileRecord` + `units` before the next save, avoiding manual migration for existing workspaces.
- **[Dropping `doc_relations` breaks un-rebuilt SQLite indexes]** → `open_index_db()` detects legacy index schema missing the clean `graph_edges`-only version marker and instructs `kb-cli index --rebuild`.
- **[Historical auto-materialized relations sitting in old `doc.meta.json`]** → Provide an explicit, idempotent migration command outside `index` (`kb-cli migrate-relations [--drop-legacy-drafts] [--dry-run]`) that strips legacy `status` fields from `doc.meta.json` `relations[]` and optionally drops unconfirmed legacy `draft` entries before `kb-cli index --rebuild`. Valid inferred edges are then projected purely as `origin="inferred"` in `graph_edges`, while obsolete inferred edges disappear permanently without violating `index` read-only guarantees.
- **[Removal of legacy relation routes/flags breaks tests expecting old behavior]** → Update affected CLI/Web tests and Agent query skill (`kb-search/SKILL.md`) in the same sub-batch, keeping all tests green.

## Migration Plan

1. **Sub-batch 1.1**: Land parser unification, single-point redaction, single-source routing, `SyncStateStore`, `(content_hash, pipeline_version)` skip, and unified `process_batch()`. Existing workspaces auto-convert `sync-state.json` on load.
2. **Sub-batch 1.2**: Land read-only `index` with `inferred` evidence, drop `doc_relations`, switch `POST /api/knowledge/edges` to `add/edit/delete`, update DocDetail/GraphView/ConfigView, and sync `kb_cli/resources/contracts/`, `rules/`, and `doc/contracts/`. On existing workspaces, run `kb-cli migrate-relations --drop-legacy-drafts --dry-run` (review output), then `kb-cli migrate-relations --drop-legacy-drafts`, followed by `kb-cli index --rebuild`.
