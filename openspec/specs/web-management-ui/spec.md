# web-management-ui Specification

## Purpose

Delivers a local loopback-only FastAPI and Vue 3 management UI for browsing, editing, merging, and monitoring the knowledge base and enhancement queue.

## Requirements

### Requirement: Loopback-Only Web Server Entry Without Authentication
The system SHALL start a local FastAPI management server via `kb-cli web [--port <port>] [--open]` reading default port from `kb-cli.yaml` (`web.port`, default `8765`) and bound exclusively to `127.0.0.1` for single-user local access without login or role permissions, serving the bundled Vite + Vue 3 + Naive UI + Monaco SPA from `kb_cli/web/static/`.

#### Scenario: Starting web server binds to loopback without auth
- **WHEN** the user runs `kb-cli web`
- **THEN** the server listens only on `127.0.0.1` using the configured port and serves the SPA and `/api/*` endpoints directly without authentication

### Requirement: Core Document, Catalog, and Enhancement Queue HTTP APIs
The system SHALL expose document/query/sync APIs (`/api/sources`, `/api/sources/{id}/sync`, `/api/catalog`, `/api/search`, `/api/docs/{doc_id}`, `/api/docs/{doc_id}/upload`, `/api/docs/{doc_id}/merge`, `/api/codegraph`, `/api/reports/validation`, `/api/governance/run`) and enhancement queue APIs (`/api/enhancement/profiles`, `/api/enhancement/jobs`, `/api/enhancement/jobs/{job_id}`, `retry`, `cancel`).

#### Scenario: Idempotent batch job submission and job-scoped merge
- **WHEN** `POST /api/enhancement/jobs` is called with `Idempotency-Key` and `docs: [{doc_id, expected_revision}]`
- **THEN** duplicate requests replay the original result, stale revisions return per-item conflicts (`409` for single doc), and `POST /api/docs/{doc_id}/merge` supports merging a specific `job_id` candidate

### Requirement: Optimistic Locking and Workspace File Lock Serialization
The system SHALL require `expected_revision` on `PUT /api/docs/{doc_id}` and `POST /api/docs/{doc_id}/merge`, returning `409 Conflict` when disk `revision` has changed, and SHALL serialize all write endpoints with `.kb-cli.lock` (`LOCK_EX`).

#### Scenario: Stale browser tab edit rejected with 409 Conflict
- **WHEN** `PUT /api/docs/{doc_id}` submits `expected_revision: 2` while disk `doc.meta.json` has `revision: 3`
- **THEN** the API returns HTTP `409 Conflict` without overwriting disk files

### Requirement: Upload, Persistence, and Rendering Security
The system SHALL sanitize uploaded filenames against path traversal and enforce file-size limits on `POST /api/docs/{doc_id}/upload`, run redaction-leak validation before persisting edits or merges (preserving `<!-- kb-cli:enhancement:start/end -->`), sanitize rendered Markdown HTML via `DOMPurify`, and configure Mermaid with `securityLevel: 'strict'`.

#### Scenario: Path traversal filename rejected on upload
- **WHEN** `POST /api/docs/{doc_id}/upload` receives a filename containing `../`
- **THEN** the request is rejected with HTTP `400` without writing outside the archive/source directory

### Requirement: Six Routed Views Built with Naive UI and Monaco Editor
The system SHALL provide six SPA routes (`/sources`, `/catalog`, `/docs/:docId`, `/quality`, `/jobs`, `/config`) using Naive UI layout/data components, `MonacoEditor` for Markdown/YAML editing, `MonacoDiffEditor` for `.proposed` and Agent `job_id` side-by-side Diff merge, and `after_event` cursor polling for job logs.

#### Scenario: Resolving pending_merge via MonacoDiffEditor modal
- **WHEN** a user opens a `pending_merge` item on `/quality` and submits a merged result in `MonacoDiffEditor`
- **THEN** `POST /api/docs/{doc_id}/merge` persists the merged content, updates index state, and removes the item from the pending-merge queue

### Requirement: Tag Facets and Perspective Filtering APIs
The system SHALL expose `GET /api/tags/facets` (accepting optional `category`, `scenario`, `status`, `preset`, `tags` without `include_needs_review` or `tag_type`, returning `{index_ready: false}` when `index.sqlite` is absent, or namespace-grouped document and symbol tag counts), and SHALL extend `GET /api/catalog` and `GET /api/search` to support `tag_mode`, `exclude_tags`, `preset`, `include_symbols`, and `owner` without `include_needs_review` or `tag_type`.

#### Scenario: Querying tag facets when index is ready or missing
- **WHEN** a client requests `GET /api/tags/facets?preset=ops`
- **THEN** the API returns namespace-grouped tag counts scoped to the `ops` preset, or `{index_ready: false, namespaces: {}}` if `index.sqlite` does not exist

### Requirement: Multi-Origin Tag Payload and Persistence
The system SHALL extend `GET /api/docs/{doc_id}` to return origin-annotated tag details (`rule_tags`, `ast_tags`, structured `llm_tags`, `extra_tags`, `excluded_tags`, and merged effective `tags`), and SHALL extend `PUT /api/docs/{doc_id}` to accept `extra_tags`, `excluded_tags`, and structured `llm_tags` (`[{tag, confidence, reason}]`), normalizing aliases, enforcing secret-redaction checks, preserving `expected_revision` optimistic locking, and refreshing `index.sqlite`.

#### Scenario: Updating curated and excluded tags via PUT /api/docs/{doc_id}
- **WHEN** a client sends `PUT /api/docs/{doc_id}` with `extra_tags`, `excluded_tags`, and matching `expected_revision`
- **THEN** the server persists normalized tags, increments `revision`, refreshes `index.sqlite`, and returns `409 Conflict` if `expected_revision` is stale

### Requirement: Catalog Perspective Switcher and DocDetail Tag Editor
The Web UI `/catalog` view SHALL provide a perspective preset switcher (`全部 / 需求分析视角 / 编码视角 / 测试视角 / 运维视角`, rendered in that order from `presets[]` returned by `GET /api/catalog`) and namespaced tag facet filters forwarding `preset`, `tags`, `tag_mode`, `exclude_tags`, `owner`, and `include_symbols` (without `include_needs_review` or `tag_type`) to both `/api/catalog` and `/api/search`; `/docs/:docId` SHALL provide a multi-origin tag viewer/editor supporting curated additions, exclusions, and `409` conflict banner handling on metadata save.

#### Scenario: Filtering catalog by Ops perspective and tag facet
- **WHEN** a user selects the "运维视角 (Ops)" preset and clicks `ops:config` in the `/catalog` tag facet panel
- **THEN** the catalog table and instant search forward `preset=ops` and `tags=ops:config` and display only matching documents

#### Scenario: Perspective switcher covers the delivery chain
- **WHEN** a client loads `/api/catalog`
- **THEN** the response `presets[]` lists `req`, `dev`, `test`, `ops` in that order with labels 需求分析视角/编码视角/测试视角/运维视角, and any workspace-defined custom presets follow afterwards

### Requirement: Rejected relationships are hidden in the interface by default

The document details page SHALL NOT list rejected relationships by default and SHALL offer a "show rejected" switch that lists them with their rejection reason. The graph canvas SHALL NOT draw rejected relationships.

#### Scenario: A rejected relationship is hidden until requested

- **GIVEN** a document whose relationship to another document was rejected
- **WHEN** the document page is opened
- **THEN** the relationship is not listed
- **WHEN** "show rejected" is switched on
- **THEN** the relationship is listed as rejected with its reason

#### Scenario: Evidence that fails to load is reported as a failure

- **WHEN** the graph page cannot load the relationship evidence of the selected node
- **THEN** the evidence panel shows an error state with the reason
- **AND** a late failure for a previously selected node does not clear the evidence of the node selected now

### Requirement: Saving an unchanged document is a no-op

`PUT /api/docs/{doc_id}` SHALL return `changed: false` and SHALL leave the revision, `doc.md`, and `doc.meta.json` untouched when the submitted content and metadata equal the stored values, including when the metadata has no `curated` or `governance` block yet.

#### Scenario: The first identical save changes nothing

- **GIVEN** a document whose metadata has no `curated` block
- **WHEN** the client saves the document with the content and the revision it just read
- **THEN** the response has `changed: false` and the stored revision
- **AND** `doc.meta.json` is byte-identical and no `curated` block was added

#### Scenario: A real change is still saved

- **WHEN** only the status, only a metadata field, or a `curated.*` field is changed
- **THEN** the response has `changed: true`, the revision advances, and the change is persisted

### Requirement: Relationship compatibility route has no ignored fields

`POST /api/docs/{doc_id}/relations` SHALL accept `target_doc_id`, `relation_type`, `expected_revision`, and the optional `note` and `reason`. The former `status` field SHALL no longer be part of the request, and a new relationship SHALL always start as `draft`; confirming a relationship uses the revisioned knowledge-edge action.

#### Scenario: A new relationship starts as a draft

- **WHEN** `POST /api/docs/{doc_id}/relations` is called with a target, a relationship type, and the current revision
- **THEN** the relationship is stored as `draft`
- **AND** confirming it requires `POST /api/knowledge/edges` with `action: confirm`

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

### Requirement: Thin Web Routers Delegating Core Document, Merge, Validation, and Queue Logic
The Web backend (`kb_cli/web/*_api.py`) SHALL act as thin HTTP routers delegating document editing, custom `.proposed` merging, validation report aggregation, extraction queues, and sync queues to `core/`, relying on `web/app.py` for `KBError` mapping without manual `try/except KBError` re-wrapping or legacy duplicate `id`/`type` keys on `GET /api/sources`.

#### Scenario: Web document edit delegates to core and preserves source hash
- **WHEN** a client calls `PUT /api/docs/{doc_id}` with updated Markdown and matching `expected_revision`
- **THEN** `docs_api.py` delegates to `core/pipeline/doc_edit.py`, preserves `source.content_hash` and `governance.machine_body_hash`, does not inject inline extraction markers, and maps any `KBError` via `web/app.py`

#### Scenario: Sources endpoint returns canonical keys only
- **WHEN** a client calls `GET /api/sources`
- **THEN** each source entry returns canonical `source_id` and `source_type` fields without redundant legacy `id` and `type` aliases

### Requirement: Removal of Manual Lock Toggle and Needs-Review Filters From Web UI
The Web UI SHALL remove explicit `lock_human_edits` toggle controls and `include_needs_review` filter toggles from `/docs/:docId`, `/catalog`, and `/config`, surfacing `.proposed` merge banners automatically whenever human edits diverge from `governance.machine_body_hash`.

#### Scenario: DocDetail renders without manual lock toggle
- **WHEN** a user opens `/docs/:docId`
- **THEN** no manual human-lock toggle is rendered, and editing the body automatically enables `.proposed` conflict protection on subsequent upstream changes
