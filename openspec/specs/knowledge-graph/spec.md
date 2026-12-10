# knowledge-graph Specification

## Purpose
Maintains the unified derived knowledge graph (`graph_edges` and `graph_evidence`), enforces strict separation between human-declared relations and machine-derived evidence, and provides clean `add`, `edit`, and `delete` relation maintenance with persistent exclusion of machine edges.

## Requirements

### Requirement: Unified Read-Only Graph Projection With Derived Inferred Evidence
The system SHALL project all relationship evidence into `graph_edges` and `graph_evidence` during indexing without mutating any file under `kb/docs/`. Projected evidence SHALL cover human `metadata` declarations from `doc.meta.json`, `markdown` links, `codegraph` edges, `extraction` citations, `metadata_entity` mentions, and derived `inferred` edges (symbol mentions and shared-entity associations).

#### Scenario: Indexing projects inferred relations without writing to doc.meta.json
- **WHEN** `kb-cli index` runs on documents sharing technical entities or mentioning code symbols
- **THEN** inferred document associations are stored in `graph_edges` and `graph_evidence` with `origin="inferred"` and `doc.meta.json` `relations[]` remains unchanged

### Requirement: Explicit Idempotent Migration for Legacy Materialized Relations
The system SHALL provide an explicit, idempotent migration command outside `kb-cli index` to strip legacy `status` fields from `doc.meta.json` `relations[]` and, when invoked with `--drop-legacy-drafts`, remove legacy unconfirmed `draft` entries (with `--dry-run` preview) so historical auto-materialized relations do not remain as phantom human declarations.

#### Scenario: Dropping legacy auto-materialized draft relations with dry-run and apply
- **WHEN** a legacy workspace contains auto-materialized `status="draft"` relations in `doc.meta.json` and the operator runs the migration with `--drop-legacy-drafts --dry-run` followed by `--drop-legacy-drafts` and `kb-cli index --rebuild`
- **THEN** `--dry-run` reports candidate removals without modifying files, the apply run strips legacy `draft` entries and remaining `status` fields idempotently, valid inferred edges appear solely as `origin="inferred"` in `graph_edges`, and obsolete inferred edges disappear permanently

### Requirement: Pure Human Relation Declarations and Add/Edit Write Contract
The system SHALL store only explicit human-declared document-to-document relations in `doc.meta.json` `relations[]` without a `status` field, serialize all `POST /api/knowledge/edges` mutations under `.kb-cli.lock` (`LOCK_EX`), expose only `add`, `edit`, and `delete`, reject `deprecated` document endpoints (`409 DOC_DEPRECATED`), and enforce source document `expected_revision` (`422 REVISION_REQUIRED`, `409 REVISION_MISMATCH`).

#### Scenario: Adding a new document relation and clearing prior exclusion
- **WHEN** a client submits `action="add"` with two active committed document endpoints, a valid predicate, and matching `expected_revision`
- **THEN** the relation is persisted in the source document's `doc.meta.json` `relations[]`, `governance.revision` increments by 1, any prior exclusion for that `edge_id` is cleared after writing the declaration, and the edge becomes immediately `active` in `graph_edges`

#### Scenario: Editing a relation note succeeds and increments revision
- **WHEN** a client submits `action="edit"` for an existing `doc -> doc` edge with updated `note` and matching `expected_revision`
- **THEN** the server updates `note` in the source document's `relations[]`, increments `governance.revision` by 1, and refreshes `graph_edges`

#### Scenario: Edit rejects stale expected_revision with 409
- **WHEN** a client submits `action="edit"` with a stale `expected_revision`
- **THEN** the server returns HTTP `409` with error code `REVISION_MISMATCH` and `current_revision` without modifying `doc.meta.json`

#### Scenario: Adding a relation to a deprecated document is rejected
- **WHEN** a client submits `action="add"` targeting a `deprecated` document
- **THEN** the server rejects the request with HTTP `409` and error code `DOC_DEPRECATED`

#### Scenario: Legacy review actions are rejected
- **WHEN** a client submits `action="confirm"`, `action="withdraw"`, `action="reject"`, or `action="restore"` to `POST /api/knowledge/edges`
- **THEN** the API rejects the request with HTTP `400` and error code `INVALID_ACTION`

### Requirement: Distinct Physical Deletion for Pure Human Edges and Persistent Exclusion for Machine Edges
The system SHALL handle `action="delete"` by `edge_id` under `LOCK_EX` (enforcing source document `expected_revision` when the source node is a document and omitting it for non-document sources): pure human edges (`metadata` only) SHALL be physically removed from `relations[]` without writing `kb/edge-reviews.json`; mixed edges SHALL write exclusion first then remove `relations[]`; pure machine edges SHALL write exclusion only without changing document `revision`.

#### Scenario: Deleting a pure human edge leaves no tombstone
- **WHEN** a user deletes an edge whose only evidence origin is `metadata` with matching `expected_revision`
- **THEN** the entry is removed from the source document's `doc.meta.json` `relations[]`, `governance.revision` increments by 1, no record is written to `kb/edge-reviews.json`, and `kb-cli index --rebuild` does not recreate the edge

#### Scenario: Deleting a mixed edge excludes machine evidence and cleans metadata
- **WHEN** a user deletes an edge backed by both `metadata` and `markdown` (or `inferred`) evidence with matching `expected_revision`
- **THEN** `kb/edge-reviews.json` records `rejected` for that `edge_id` before removing the entry from `doc.meta.json` `relations[]`, `governance.revision` increments by 1, and the edge remains hidden after `kb-cli index --rebuild`

#### Scenario: Deleting a pure machine edge preserves document revision
- **WHEN** a user deletes a `sym -> sym` or `doc -> entity` edge with no `metadata` evidence
- **THEN** `kb/edge-reviews.json` records `rejected` for that `edge_id`, source document `governance.revision` is unchanged, and the edge remains hidden after `kb-cli index --rebuild`

#### Scenario: Deleting a document-sourced edge with stale revision fails
- **WHEN** a client submits `action="delete"` for a `doc -> doc` edge with stale `expected_revision`
- **THEN** the server returns HTTP `409` with `REVISION_MISMATCH` without modifying `doc.meta.json` or `kb/edge-reviews.json`

### Requirement: Persistent-State Idempotent Retry and Corrupt Exclusion Degradation
The system SHALL determine `delete` completion from persisted files so retrying an interrupted mixed-edge deletion completes any remaining write rather than short-circuiting, returning `200` idempotently once persisted files reflect deletion, `404 EDGE_NOT_FOUND` only when `edge_id` exists in neither `graph_edges` nor `kb/edge-reviews.json`, `GRAPH_PROJECTION_PENDING` when index refresh fails after persistence, and `EDGE_REVIEWS_CORRUPT` when `kb/edge-reviews.json` is unreadable.

#### Scenario: Retrying a mixed-edge delete interrupted after exclusion write
- **WHEN** a previous `delete` wrote `rejected` to `kb/edge-reviews.json` but failed before removing the entry from `doc.meta.json` `relations[]`, and the client retries `delete`
- **THEN** the server removes the remaining `relations[]` entry, refreshes the index, and returns HTTP `200`; a subsequent retry returns HTTP `200` idempotently

#### Scenario: Deleting an unknown edge_id returns 404
- **WHEN** a client submits `action="delete"` for an `edge_id` absent from both `graph_edges` and `kb/edge-reviews.json`
- **THEN** the server returns HTTP `404` with error code `EDGE_NOT_FOUND`

#### Scenario: Index refresh failure after persistent write reports GRAPH_PROJECTION_PENDING
- **WHEN** `delete` persists its file updates successfully but index projection refresh fails
- **THEN** the API returns error code `GRAPH_PROJECTION_PENDING` advising `kb-cli index`, and running `kb-cli index` brings `graph_edges` into sync with the persisted deletion

#### Scenario: Corrupt exclusion store blocks relation mutations
- **WHEN** `kb/edge-reviews.json` contains invalid JSON and a client calls `POST /api/knowledge/edges`
- **THEN** the server refuses writes with error code `EDGE_REVIEWS_CORRUPT` including `path` and `backup_path`
