# Spec Delta

## ADDED Requirements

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
