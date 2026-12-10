# Spec Delta

## ADDED Requirements

### Requirement: Simplified Relation Maintenance Without Review UI or Deleted-Edge Lists
The Web UI `/docs/:docId` and `/graph` views SHALL use `POST /api/knowledge/edges` with `add`, `edit`, and `delete` only, removing relationship confirmation buttons, review badges, legacy `/api/docs/{doc_id}/relations` routes, `allow_draft_unlock` controls, and deleted-edge restore lists. DocDetail SHALL support deleting Outgoing and Incoming relations, and multi-edge CodeGraph rows SHALL require per-edge deletion rather than implicit batch exclusion.

#### Scenario: Deleting an incoming document relation from DocDetail
- **WHEN** a user opens document B's detail page and clicks delete on an incoming `doc -> doc` relation from document A
- **THEN** the UI submits `action="delete"` with the edge's `edge_id` and document A's `expected_revision` to `POST /api/knowledge/edges`

#### Scenario: Multi-edge CodeGraph row requires per-edge deletion
- **WHEN** document A and document B are connected by 3 resolved `sym -> sym` CodeGraph edges aggregated in DocDetail
- **THEN** DocDetail allows expanding individual symbol edges (or navigating to `/graph`) to delete a specific `edge_id` rather than batch-excluding all 3 edges in one click

### Requirement: Graceful Relation-Section Degradation on Pending Projection
When `graph_projection_state` is pending, `GET /api/docs/{doc_id}` SHALL still return document content and metadata with an empty `relations` payload and `relations_status: "projection_pending"` (plus `GRAPH_PROJECTION_PENDING` indicator), allowing the detail page to remain readable while flagging only the relations panel as pending.

#### Scenario: Opening DocDetail while graph projection is pending
- **WHEN** `GET /api/docs/{doc_id}` is requested while `graph_projection_state` is pending
- **THEN** the response returns HTTP `200` with `content`, `meta`, empty `relations.outgoing` and `relations.incoming`, and `relations_status: "projection_pending"`

### Requirement: Core-Backed Read-Only Catalog and Graph View Endpoints
The Web API `GET /api/catalog` SHALL open `index.sqlite` read-only using the shared `query_docs_meta` filter, and `GET /api/graph` SHALL delegate graph assembly to a `core` graph view builder that filters `graph_edges` in SQL by the selected non-`deprecated` node set rather than scanning all workspace edges in Python.

#### Scenario: Graph view excludes deprecated endpoints and filters in SQL
- **WHEN** `GET /api/graph` is requested for a filtered set of documents
- **THEN** only `active` edges between non-`deprecated` nodes in the loaded scope are returned from the core graph view builder
