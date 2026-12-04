# kb-index Specification

## Purpose

Maintains transactional SQLite metadata and codegraph indexes alongside catalog exports, workspace file locking, and crash-safe atomic document commit ordering.

## Requirements

### Requirement: Transactional SQLite Index and Catalog Export
The system SHALL maintain `kb/index/index.sqlite` with the 7 contract tables (`index_meta`, `docs_meta`, `doc_tags`, `doc_entities`, `doc_relations`, `code_symbols`, `code_edges`) inside atomic SQLite transactions, increment `index_meta.generation_id`, and export a matching-generation `kb/index/catalog.json` without storing `doc.md` full text.

#### Scenario: Rebuilding index from Git-tracked kb/docs
- **WHEN** `kb-cli index --rebuild` runs on a newly cloned workspace containing only `kb/docs/`
- **THEN** `index.sqlite` and `catalog.json` are rebuilt from `kb/docs/` with `rebuild_state` transitioning from `in_progress` to `ready`

### Requirement: Workspace File Locking and Atomic Commit Ordering
The system SHALL coordinate concurrent access via `.kb-cli.lock` (`LOCK_EX` for writes, `LOCK_SH` for reads) and commit document updates in strict order (`tmp` write -> `sync-state.json` `committing` -> `os.replace` `doc.meta.json` -> `os.replace` `doc.md` -> SQLite transaction -> `catalog.json` -> `done`).

#### Scenario: Recovery from interrupted commit
- **WHEN** a previous run crashed while an item in `sync-state.json` was marked `committing`
- **THEN** the next pipeline run recovers that item from the source file, ensures `doc.meta.json` and `doc.md` match, and commits the index without duplicating `revision`

### Requirement: Extended Tag Columns, AST Symbol Tag Table, and Safe Migration
The system SHALL store `namespace`, `origin` (`rule | ast | llm | curated`), and `confidence` on `doc_tags`, SHALL maintain a `symbol_tags (symbol_id, tag, tag_lower, namespace, origin)` table in `kb/index/index.sqlite` inside the same atomic indexing transactions, and SHALL compute `doc_tags` and `docs_meta.tags_json` from `(tags ∪ ast_tags ∪ llm_tags ∪ curated.extra_tags) - curated.excluded_tags`. Existing v1.1 `index.sqlite` databases SHALL be detected and migrated idempotently (`ALTER TABLE doc_tags ADD COLUMN ...` before creating indexes on new columns).

#### Scenario: Transactional index rebuild with multi-origin tags
- **WHEN** `kb-cli index --rebuild` runs on documents containing `tags`, `llm_tags`, `curated.extra_tags`, and `curated.excluded_tags`
- **THEN** `doc_tags` contains the deduplicated effective tags with accurate `namespace`, `confidence`, and highest-precedence `origin` (`curated > llm > ast > rule`), and `symbol_tags` is populated for all extracted code symbols

#### Scenario: Incremental index ordering and repo-scoped cleanup
- **WHEN** `kb-cli index` runs incrementally or rebuilds CodeGraph for a `repo_id`
- **THEN** stale `symbol_tags` for invalidated documents or that `repo_id` are replaced before finalizing `doc_tags` and `docs_meta.tags_json` so document-level AST tags stay consistent

#### Scenario: Upgrading an existing v1.1 SQLite index
- **WHEN** `open_index_db` or `kb-cli index` opens a v1.1 `index.sqlite` lacking `doc_tags.namespace`, `doc_tags.origin`, or `symbol_tags`
- **THEN** the database is migrated in a transaction without `OperationalError` before any tag queries execute

### Requirement: Index Extraction Reference Dependencies
The index SHALL project cited reference dependencies and base fingerprints from committed document records. Incremental indexing SHALL refresh the extraction state of direct dependents when a reference's base fingerprint or availability changes. A full rebuild SHALL derive equivalent states from the committed documents.

#### Scenario: A reference changes during an incremental update
- **GIVEN** documents A and C both exist in the index, and only A's last applied extraction cites B
- **WHEN** an incremental index update changes B's base fingerprint or records its deprecation or removal
- **THEN** A's derived extraction state is refreshed before export, including when B is the only document reindexed
- **AND** C's state is unaffected by B's change

#### Scenario: A dependency is transitive
- **GIVEN** A cites B's base and B cites C's base
- **WHEN** C changes and B's committed base stays the same
- **THEN** B becomes stale and that change to B's extraction state alone does not invalidate A

#### Scenario: A full rebuild encounters documents in a different order
- **WHEN** the index is rebuilt with the dependent document processed before its cited reference
- **THEN** the exported extraction state matches the result of incremental indexing over the same committed documents
