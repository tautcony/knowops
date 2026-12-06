# Spec Delta

## MODIFIED Requirements

### Requirement: Transactional SQLite Index and Catalog Export
The system SHALL maintain `kb/index/index.sqlite` with the derived contract tables (`index_meta`, `docs_meta`, `doc_tags`, `symbol_tags`, `doc_entities`, `code_symbols`, `code_edges`, `graph_nodes`, `graph_edges`, `graph_evidence`, `doc_reference_deps`) inside atomic SQLite transactions without a redundant `doc_relations` table, increment `index_meta.generation_id`, and export a matching-generation `kb/index/catalog.json` without storing `doc.md` full text or writing back to `kb/docs/`.

#### Scenario: Rebuilding index from Git-tracked kb/docs
- **WHEN** `kb-cli index --rebuild` runs on a newly cloned workspace containing only `kb/docs/`
- **THEN** `index.sqlite` and `catalog.json` are rebuilt from `kb/docs/` with `rebuild_state` transitioning from `in_progress` to `ready`, no `doc_relations` table is created, and zero files under `kb/docs/` are modified
