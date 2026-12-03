## ADDED Requirements

### Requirement: Loopback-Only Web Server Entry
The system SHALL start a local FastAPI management server via `kb-cli web [--port 8765] [--open]` bound exclusively to `127.0.0.1`, serving the bundled SPA frontend and reusing `kb_cli.core` with no external database.

#### Scenario: Starting web server binds to loopback
- **WHEN** the user runs `kb-cli web --port 8765`
- **THEN** the server listens only on `127.0.0.1:8765` and serves the management UI and `/api/*` endpoints

### Requirement: Eleven Core Management HTTP APIs
The system SHALL expose `GET /api/sources`, `POST /api/sources/{id}/sync`, `GET /api/catalog`, `GET /api/search`, `GET /api/docs/{doc_id}`, `PUT /api/docs/{doc_id}`, `POST /api/docs/{doc_id}/upload`, `POST /api/docs/{doc_id}/merge`, `GET /api/codegraph`, `GET /api/reports/validation`, and `POST /api/governance/run`.

#### Scenario: Fetching document bundle and bidirectional relations
- **WHEN** `GET /api/docs/{doc_id}` is called
- **THEN** the response includes `doc.md`, `doc.meta.json`, any local `.proposed` / `.proposed.json` files, and outgoing/incoming relations

### Requirement: Optimistic Locking and Workspace File Lock Serialization
The system SHALL require `expected_revision` on `PUT /api/docs/{doc_id}` and `POST /api/docs/{doc_id}/merge`, returning `409 Conflict` when disk `revision` has changed, and SHALL serialize all write endpoints with `.kb-cli.lock` (`LOCK_EX`).

#### Scenario: Stale browser tab edit rejected with 409 Conflict
- **WHEN** `PUT /api/docs/{doc_id}` submits `expected_revision: 2` while disk `doc.meta.json` has `revision: 3`
- **THEN** the API returns HTTP `409 Conflict` without overwriting disk files

### Requirement: Upload, Persistence, and Rendering Security
The system SHALL sanitize uploaded filenames against path traversal and enforce file-size limits on `POST /api/docs/{doc_id}/upload`, run redaction-leak validation before persisting edits or merges, sanitize rendered Markdown HTML (disabling raw `<script>` and inline handlers), and configure Mermaid with `securityLevel: 'strict'`.

#### Scenario: Path traversal filename rejected on upload
- **WHEN** `POST /api/docs/{doc_id}/upload` receives a filename containing `../`
- **THEN** the request is rejected with HTTP `400` without writing outside the archive/source directory

### Requirement: Five Core Management UI Views
The system SHALL provide five UI views in the SPA: Data Sources & Sync Panel, 6-Category 25-Scenario Catalog & Multi-Dimensional Filter, Dual-Pane Preview & Metadata Editor (with Upload New Version), Cross-Category Relation Graph View, and Quality & Pending-Merge Todo Board (with side-by-side Diff merge).

#### Scenario: Resolving pending_merge via Diff view
- **WHEN** an operator opens a `pending_merge` item on the Quality Board and submits a merged result
- **THEN** `POST /api/docs/{doc_id}/merge` persists the merged content, cleans up `.proposed*`, refreshes `index.sqlite`, and removes the item from the pending-merge queue
