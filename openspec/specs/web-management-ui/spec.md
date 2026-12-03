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
