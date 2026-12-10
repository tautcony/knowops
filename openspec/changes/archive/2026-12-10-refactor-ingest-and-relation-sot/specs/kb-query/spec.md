# Spec Delta

## MODIFIED Requirements

### Requirement: Metadata Directory Routing via Browse
The system SHALL provide `kb-cli browse` using the shared `query_docs_meta` filter over `docs_meta` and `doc_tags` by `category`, `scenario`, `tag_type`, `tags`, `owner`, and `status`, returning matching document summaries and `generation_id` even when `graph_projection_state` is pending.

#### Scenario: Browsing published documents by category and tag
- **WHEN** the user runs `kb-cli browse --category code --tags auth --status published --json`
- **THEN** the CLI returns matching `docs` with `doc_id`, `title`, `category`, `scenario`, `summary`, `status`, `update_state`, `revision`, `owner`, and `updated_at`

#### Scenario: Browse remains available when graph projection is pending
- **WHEN** `graph_projection_state` is pending and the user runs `kb-cli browse --category code --json`
- **THEN** `browse` succeeds and returns matching documents without raising `GRAPH_PROJECTION_PENDING`

### Requirement: Scoped Ripgrep Search
The system SHALL provide `kb-cli search <query>` that narrows candidates using the shared `query_docs_meta` filter (`category`, `scenario`, `tag_type`, `tags`, `entity`, `related-to`, `status`), resolves `--related-to` exclusively from `graph_edges` (`effective_state="active"` with non-`deprecated` document endpoints), trusts indexed `docs_meta.llm_processing_state`, and executes targeted `rg` (ripgrep) on candidate `doc.md` and current `extraction.md` files on disk.

#### Scenario: Searching two-character Chinese term and error code
- **WHEN** the user runs `kb-cli search "鉴权" --category code --json` or `kb-cli search "KP_AUTH_001" --json`
- **THEN** `rg` matches exact line numbers and section headings on disk and returns ranked `hits` with `revision`, `content_hash`, `start_line`, `end_line`, `matched_lines`, and `snippet`

#### Scenario: Related search excludes deprecated endpoints and rejected edges
- **WHEN** document A links to deprecated document B and has a deleted edge to document C, and the user runs `kb-cli search "auth" --related-to A --json`
- **THEN** neither B nor C is included in search candidates or `relationship_paths`

### Requirement: Optimistic Revision-Checked Fetch and Relation Expand
The system SHALL provide `kb-cli fetch <doc_id> [--section <anchor> | --lines A-B] [--revision <N>] [--with-meta]` holding `LOCK_SH` during version check and file read, and `kb-cli expand <doc_id> [--depth 1] [--direction both|out|in] [--include-entity-candidates] [--include-rejected]` reading document-to-document edges exclusively from `graph_edges` and excluding `deprecated` endpoints by default.

#### Scenario: Concurrent update causes revision mismatch on fetch
- **WHEN** `kb-cli fetch <doc_id> --lines 10-20 --revision 2 --json` is called after the document has updated to `revision: 3`
- **THEN** the CLI returns error code `REVISION_MISMATCH` along with `current_revision: 3`

#### Scenario: Expand traverses active non-deprecated graph edges
- **WHEN** `kb-cli expand <doc_id> --json` runs on a document with active, rejected, and deprecated-target edges in `graph_edges`
- **THEN** only `active` edges whose peer document is not `deprecated` are returned and traversed

## ADDED Requirements

### Requirement: Unified Consumer Visibility Matrix and Diagnostic Overrides
The system SHALL enforce `effective_state="active"` and non-`deprecated` document endpoints by default across all retrieval consumers (`search --related-to`, `expand`, `graph`, `/api/knowledge/edges`, `/api/knowledge/paths`, `codegraph`, `/api/codegraph`, and read-only MCP), while supporting explicit diagnostic flags (`--effective-state rejected`, `--include-rejected`, `--include-deprecated`) to inspect excluded edges or deprecated endpoints.

#### Scenario: Path query and codegraph API exclude deprecated endpoints by default
- **WHEN** a client calls `GET /api/knowledge/paths` or `GET /api/codegraph` across documents where one target document is `deprecated`
- **THEN** paths and resolved code edges touching the `deprecated` document are omitted by default

#### Scenario: Diagnostic graph query inspects rejected edges and deprecated endpoints
- **WHEN** a user runs `kb-cli graph doc:<id> --effective-state rejected --include-deprecated --json` (or equivalent MCP/API call)
- **THEN** excluded edges and edges targeting `deprecated` documents are returned for diagnosis

### Requirement: Consistent GRAPH_PROJECTION_PENDING Failure on Relation Queries
The system SHALL return error code `GRAPH_PROJECTION_PENDING` without runtime `kb/edge-reviews.json` fallback whenever `graph_projection_state` is pending and a caller invokes a relation-dependent query (`search --related-to`, `expand`, `graph`, `/api/knowledge/edges`, `/api/knowledge/paths`, `codegraph`, `/api/codegraph`, or read-only MCP relation tools), while `browse`, ordinary `search`, and `fetch` remain available.

#### Scenario: Relation-dependent CLI, Web, and MCP queries fail cleanly when projection is pending
- **WHEN** `index_meta.graph_projection_state` is pending and a caller invokes `kb-cli expand`, `kb-cli codegraph --mode callers`, `GET /api/codegraph`, or `GET /api/knowledge/paths`
- **THEN** each returns `GRAPH_PROJECTION_PENDING` advising `kb-cli index`, while `kb-cli browse`, `kb-cli search <query>` (without `--related-to`), and `kb-cli fetch` continue to succeed
