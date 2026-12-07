# Spec Delta

## MODIFIED Requirements

### Requirement: Extended Tag Columns, AST Symbol Tag Table, and Safe Migration
The system SHALL store `namespace`, `origin` (`rule | ast | llm | curated`), and `confidence` on `doc_tags` without the redundant `is_curated` column and without `docs_meta.tag_type`, SHALL maintain `symbol_tags (symbol_id, tag, tag_lower, namespace, origin)` in `kb/index/index.sqlite` inside the same atomic indexing transactions, and SHALL compute `doc_tags` and `docs_meta.tags_json` from `(tags ∪ ast_tags ∪ llm_tags ∪ curated.extra_tags) - curated.excluded_tags`. Legacy indexes containing removed columns SHALL require `kb-cli index --rebuild`.

#### Scenario: Transactional index rebuild with multi-origin tags
- **WHEN** `kb-cli index --rebuild` runs on documents containing `tags`, structured `llm_tags`, `curated.extra_tags`, and `curated.excluded_tags`
- **THEN** `doc_tags` contains the deduplicated effective tags with accurate `namespace`, `confidence`, and highest-precedence `origin` (`curated > llm > ast > rule`) without an `is_curated` column, and `symbol_tags` is populated for all extracted code symbols

#### Scenario: Incremental index ordering and repo-scoped cleanup
- **WHEN** `kb-cli index` runs incrementally or rebuilds CodeGraph for a `repo_id`
- **THEN** stale `symbol_tags` for invalidated documents or that `repo_id` are replaced before finalizing `doc_tags` and `docs_meta.tags_json` so document-level AST tags stay consistent

#### Scenario: Upgrading an existing v1.1 SQLite index
- **WHEN** `open_index_db` opens a pre-Stage-2 `index.sqlite` containing removed schema columns
- **THEN** the system reports that `kb-cli index --rebuild` is required rather than running partial column shims

### Requirement: Index Extraction Reference Dependencies
The index SHALL project cited reference dependencies and base fingerprints from committed document records and pass its active connection or `doc_id -> doc_dir` map into staleness checks without opening nested SQLite connections. Incremental indexing SHALL refresh the extraction state of direct dependents via `doc_reference_deps` only when a cited reference's base fingerprint or availability changes, and a full rebuild SHALL derive equivalent states.

#### Scenario: A reference changes during an incremental update
- **GIVEN** documents A and C both exist in the index, and only A's last applied extraction cites B
- **WHEN** an incremental index update changes B's base fingerprint or records its deprecation or removal
- **THEN** A's derived extraction state is refreshed before export using the active index context without nested SQLite connections, including when B is the only document reindexed
- **AND** C's state is unaffected by B's change

#### Scenario: A dependency is transitive
- **GIVEN** A cites B's base and B cites C's base
- **WHEN** C changes and B's committed base stays the same
- **THEN** B becomes stale and that change to B's extraction state alone does not invalidate A

#### Scenario: A full rebuild encounters documents in a different order
- **WHEN** the index is rebuilt with the dependent document processed before its cited reference
- **THEN** the exported extraction state matches the result of incremental indexing over the same committed documents
