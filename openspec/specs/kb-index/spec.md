# kb-index Specification

## Purpose

Maintains transactional SQLite metadata and codegraph indexes alongside catalog exports, workspace file locking, and crash-safe atomic document commit ordering.

## Requirements

### Requirement: Transactional SQLite Index and Catalog Export
The system SHALL maintain `kb/index/index.sqlite` with the derived contract tables (`index_meta`, `docs_meta`, `doc_tags`, `symbol_tags`, `doc_entities`, `code_symbols`, `code_edges`, `graph_nodes`, `graph_edges`, `graph_evidence`, `doc_reference_deps`) inside atomic SQLite transactions without a redundant `doc_relations` table, increment `index_meta.generation_id`, and export a matching-generation `kb/index/catalog.json` without storing `doc.md` full text or writing back to `kb/docs/`.

#### Scenario: Rebuilding index from Git-tracked kb/docs
- **WHEN** `kb-cli index --rebuild` runs on a newly cloned workspace containing only `kb/docs/`
- **THEN** `index.sqlite` and `catalog.json` are rebuilt from `kb/docs/` with `rebuild_state` transitioning from `in_progress` to `ready`, no `doc_relations` table is created, and zero files under `kb/docs/` are modified

### Requirement: Workspace File Locking and Atomic Commit Ordering
The system SHALL coordinate concurrent access via `.kb-cli.lock` (`LOCK_EX` for writes, `LOCK_SH` for reads) and commit document updates in strict order (`tmp` write -> `sync-state.json` `committing` -> `os.replace` `doc.meta.json` -> `os.replace` `doc.md` -> SQLite transaction -> `catalog.json` -> `done`).

#### Scenario: Recovery from interrupted commit
- **WHEN** a previous run crashed while an item in `sync-state.json` was marked `committing`
- **THEN** the next pipeline run recovers that item from the source file, ensures `doc.meta.json` and `doc.md` match, and commits the index without duplicating `revision`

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

### Requirement: Relationship review decisions are shared knowledge-base data
The system SHALL persist current edge review decisions at `kb/edge-reviews.json` and SHALL migrate a valid legacy `.kb-cli/edge-reviews.json` under the exclusive workspace lock when indexing or a review write first needs the shared store. The canonical file SHALL take precedence when both paths exist.

#### Scenario: First index migrates a valid legacy file
- **GIVEN** a valid legacy decision file exists and `kb/edge-reviews.json` does not
- **WHEN** an index run starts under the exclusive workspace lock
- **THEN** the canonical file is written atomically with the same decisions, and a later rebuild preserves them

#### Scenario: First review write migrates a valid legacy file
- **GIVEN** a valid legacy decision file exists and the canonical file does not
- **WHEN** a review or rejection is written under the exclusive workspace lock
- **THEN** the existing decisions are present in the canonical file before the new decision is applied

#### Scenario: Canonical file wins when both paths exist
- **GIVEN** both files exist with different valid decisions
- **WHEN** the index or review API reads the decisions
- **THEN** it uses the canonical decisions and leaves the legacy file unchanged

#### Scenario: Corrupt legacy file is not migrated
- **GIVEN** the canonical file is absent and the legacy file is corrupt
- **WHEN** indexing reads review decisions or a review write is attempted
- **THEN** the legacy bytes are preserved, no canonical decision file is written from them, and the existing corruption warning or write error is reported

#### Scenario: Corrupt canonical file remains authoritative
- **GIVEN** the canonical file exists but is corrupt, with or without a legacy file
- **WHEN** a review write is attempted
- **THEN** the write fails with `EDGE_REVIEWS_CORRUPT`, preserves the canonical bytes, and does not replace them with legacy decisions

#### Scenario: Canonical review file is tracked by default
- **WHEN** a newly initialized workspace checks `kb/edge-reviews.json` against the generated ignore rules
- **THEN** the path is not ignored

### Requirement: Index Links in Committed Markdown
The index SHALL create a directed `references` relation when a Markdown inline or reference link in the committed base document uniquely identifies another active indexed document. It SHALL resolve relative and source-root paths within the same source and application paths of the form `/docs/<doc_id>` by document ID, ignoring query strings and fragments.

#### Scenario: A document links to one target more than once
- **GIVEN** document A contains inline and reference-style links to document B, including a link with a section fragment
- **WHEN** the index refreshes
- **THEN** one outgoing `references` edge from A to B appears in the document details, graph, and CLI expansion
- **AND** the same edge appears as an incoming reference for B
- **AND** the Web APIs identify the edge as originating from Markdown and expose it as read-only

#### Scenario: Links without a unique document target
- **WHEN** the Markdown contains external URLs, unresolved or ambiguous destinations, same-document links, images, or links inside code
- **THEN** these constructs produce no edge

#### Scenario: A target arrives or becomes unavailable
- **GIVEN** document A links to a source file that is not indexed yet
- **WHEN** only the target document is subsequently indexed
- **THEN** A's link becomes an edge
- **WHEN** the target document is removed or deprecated, or A removes the link
- **THEN** the link-derived edge disappears
- **AND** a full rebuild produces the same relationships for the resulting committed documents

#### Scenario: A matching metadata relationship already exists
- **GIVEN** document A has a metadata `references` relation to B and a matching body link
- **WHEN** the index refreshes
- **THEN** the metadata relation takes precedence and appears once
- **AND** removing the metadata relation exposes the body-link edge if the link still exists

### Requirement: A schema migration announces the pending graph projection

Migration SHALL mark an unbuilt graph projection pending. Until indexing completes, graph queries SHALL return `GRAPH_PROJECTION_PENDING` with `kb-cli index` as the remedy. Document details SHALL use stored relationships and review decisions; relationship writes SHALL complete projection first.

#### Scenario: An upgraded workspace is read before it is reindexed

- **GIVEN** an index built by an earlier version that contains a confirmed relationship
- **WHEN** `GET /api/docs/{doc_id}` is called before `kb-cli index`
- **THEN** the relationship is reported as `confirmed`
- **AND** `kb-cli graph doc:<doc_id>` fails with `GRAPH_PROJECTION_PENDING` and a message that names `kb-cli index`

#### Scenario: A relationship is deleted before the workspace is reindexed

- **WHEN** the confirmed relationship is withdrawn through `POST /api/knowledge/edges` before `kb-cli index`
- **THEN** the request succeeds and document details no longer report the relationship

#### Scenario: Reindexing clears the pending state

- **WHEN** `kb-cli index` runs
- **THEN** graph queries return the projected edges and no longer report `GRAPH_PROJECTION_PENDING`

#### Scenario: An index that was migrated by an earlier build is recognised

- **GIVEN** an index whose graph tables exist but are empty while stored relationships exist, and that carries no projection state
- **WHEN** a graph query runs
- **THEN** it reports `GRAPH_PROJECTION_PENDING` until the next index run
