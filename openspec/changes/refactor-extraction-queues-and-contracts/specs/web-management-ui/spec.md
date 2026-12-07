# Spec Delta

## MODIFIED Requirements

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

## ADDED Requirements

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
