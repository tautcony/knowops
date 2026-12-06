# Proposal

## Why

`kb-cli` has accumulated two layers of structural debt that block clean extensibility and reliable human maintenance:
1. The ingest/pipeline foundation splits parser paradigms (`ParseResult` vs `BaseParser`), duplicates extension routing in four places, patches multi-unit splitting onto a flat `sync-state.json`, and diverges across four orchestration paths (causing chunked `validate` reports to silently return zero).
2. `run_index` violates index immutability by writing machine-inferred draft relations back into `kb/docs/.../doc.meta.json`, while relation queries split across `doc_relations` and `graph_edges` and carry legacy review states (`confirm`, `withdraw`, `reject`, `draft`) that pollute human curation.

This Stage 1 change (`doc/07`) establishes a clean, single-source-of-truth foundation for parsing, pipeline orchestration, knowledge graph projection, and relation maintenance before Stage 2 (`doc/08`) tackles extraction storage, queues, and metadata schema upgrades.

## What Changes

### Sub-batch 1.1: Ingest & Pipeline Foundation
- **BREAKING**: Retire `ParseResult`, `TextFunctionParserAdapter`, `sections_hint`, and `ParserContext.redact_sensitive`; unify all parsers on `BaseParser` (with `TextBaseParser` for text/code) and typed `ParsedUnit` (`content`, `content_kind`, `redacted_count`).
- Centralize sensitive-data redaction at a single ingest boundary; prohibit individual parsers from calling `redact_text()`.
- **BREAKING**: Consolidate extension and code-fence language routing into parser declarations (`supported_extensions`, `extension_languages`) + `taxonomy.yaml` (`parsers:[]` only); remove hardcoded allowlists in `doc_utils.py`, dead `taxonomy.yaml` keys, and `_EXT_LANG_MAP` in `normalize.py`.
- **BREAKING**: Restructure `kb/sources/sync-state.json` from flat `items` with ad-hoc split flags (`is_split_parent`, `parent_source_key`, `deprecation_pending`, `reactivate`, `::` keys) into nested `SourceFileRecord -> units: dict[str, ProducedDocRecord]`, encapsulated behind `SyncStateStore`.
- Apply `(content_hash, pipeline_version)` incremental skip checks to both parent files (`sync`) and split child units (`ingest`), and hash the bundled `meta.schema.json` in `compute_pipeline_version`.
- Unify worker-chunk, local-thread-chunk, and single-batch execution into `process_batch()`, fix `_merge_chunk_reports` to aggregate `validate_docs` fields accurately, pass explicit `SourceOrigin` into `ingest_items` (removing `update.py`'s post-hoc `ingested.json` patching), route `normalize --reprocess` through `meta` instead of writing `kb/docs/` directly, split `sync.py` into `GitSourceSyncer` / `LocalDirSourceSyncer` (preserving `upload` `source_type`), and extract shared `core/io_utils.py` and `parsers/common.py`.

### Sub-batch 1.2: Relation Single Source of Truth & Query Consolidation
- **BREAKING**: Stop `run_index` from writing back to `kb/docs/.../doc.meta.json`; move `materialize_draft_relations` inference (symbol mentions and shared entities) into `project_graph_in_tx` as derived `origin="inferred"` evidence. `doc.meta.json.relations[]` becomes 100% pure human declarations without `status: draft|confirmed`.
- **BREAKING**: Drop the redundant `doc_relations` table from `index_schema.sql` (requires `kb-cli index --rebuild`); `graph_edges` + `graph_evidence` become the sole relation query store.
- **BREAKING**: Replace relation write actions with `add | edit | delete` on `POST /api/knowledge/edges` and remove legacy `confirm`, `withdraw`, `reject`, `restore`, `POST/DELETE /api/docs/{doc_id}/relations`, `graph.allow_draft_unlock`, and `--review-state`:
  - Pure human edges (`metadata` only) are physically deleted from `doc.meta.json.relations[]` with zero tombstone in `kb/edge-reviews.json`.
  - Mixed edges (`metadata` + machine evidence) write exclusion to `kb/edge-reviews.json` first, then remove `relations[]`, with persistent-state idempotent retry.
  - Pure machine edges write exclusion to `kb/edge-reviews.json` only.
- Unify all relation consumers (`search --related-to`, `expand`, `graph`, `codegraph`, DocDetail, GraphView) on `graph_edges`, filtering out `deprecated` endpoints in default retrieval queries and returning `GRAPH_PROJECTION_PENDING` (no runtime JSON fallback) when projection is pending.
- Degrade `GET /api/docs/{doc_id}` gracefully on `GRAPH_PROJECTION_PENDING` (return body/meta + empty relations + `relations_status: "projection_pending"`), support Outgoing/Incoming deletion and multi-edge CodeGraph drill-down on DocDetail, move `build_graph_view` from `web/graph_api.py` into `core/` with SQL node-set filtering, extract shared `query_docs_meta`, and slim `search_docs` to trust indexed `llm_processing_state`.

## Capabilities

### New Capabilities
- `knowledge-graph`: Unified derived graph projection (`graph_edges` + `graph_evidence` including `inferred` evidence, read-only over `kb/docs/`), `add/edit/delete` relation maintenance contract with human-edge physical deletion and machine-edge persistent exclusion, and `GRAPH_PROJECTION_PENDING` / `EDGE_REVIEWS_CORRUPT` degradation.

### Modified Capabilities
- `rich-doc-parsers`: Unify all parsers on `BaseParser`, single-point redaction, parser-declared extensions/languages, single `parsers:[]` routing schema, and `normalize --reprocess` delegating persistence to `meta`.
- `source-sync`: Structure `sync-state.json` into `SourceFileRecord` and nested `ProducedDocRecord` units, apply `(content_hash, pipeline_version)` skip rules for parent and split child units, and preserve `upload` source type.
- `governance-pipeline`: Unify batch orchestration into `process_batch()`, fix chunked validation report aggregation, enforce `normalize` read-only boundary over `kb/docs/`, hash bundled schema in `compute_pipeline_version`, and preserve human `relations[]` during upstream updates and `.proposed` merges.
- `kb-index`: Remove `doc_relations` table and enforce strict read-only indexing over `kb/docs/` (no `materialize_draft_relations` write-back).
- `kb-query`: Route `search`, `expand`, `codegraph`, and `browse`/`catalog` through `graph_edges` + shared `query_docs_meta`, filter `deprecated` endpoints in default queries, trust indexed `llm_processing_state`, and return `GRAPH_PROJECTION_PENDING` on relation-dependent queries.
- `web-management-ui`: Remove relationship review controls/actions and legacy relation routes, support Outgoing/Incoming deletion and multi-edge CodeGraph drill-down in DocDetail, expose `relations_status: "projection_pending"` in `GET /api/docs/{doc_id}`, and move graph query engine into `core/`.

## Impact

- **Core Python modules**: `kb_cli/parsers/*`, `kb_cli/core/doc_utils.py`, `kb_cli/core/io_utils.py` (new), `kb_cli/core/pipeline/{sync,ingest,normalize,meta,validate,update,merge_review,runner,sources}.py`, `kb_cli/core/search/{index,query,codegraph,knowledge_graph}.py`, `kb_cli/core/db.py`, `kb_cli/cli.py`.
- **Web backend & frontend**: `kb_cli/web/{docs_api,graph_api}.py`, `web/src/api/client.ts`, `web/src/views/{DocDetailView,GraphView,ConfigView}.vue`.
- **Contracts & skills**: `kb_cli/resources/contracts/{taxonomy.yaml,index_schema.sql,meta.schema.json}` (plus `rules/` and `doc/contracts/` copies), `kb_cli/resources/skills/agent/kb-search/SKILL.md`.
- **Upgrade requirement**: Workspaces upgrading to Sub-batch 1.2 must run `kb-cli index --rebuild` to drop `doc_relations` and populate `graph_edges` with `inferred` evidence.
