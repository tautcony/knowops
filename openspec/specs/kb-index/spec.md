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
