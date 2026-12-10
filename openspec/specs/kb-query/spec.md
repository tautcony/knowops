# kb-query Specification

## Purpose

Provides structured metadata browsing, scoped ripgrep full-text search, optimistic revision-checked document fetching, relation graph expansion, and degraded-source reporting.

## Requirements

### Requirement: Metadata Directory Routing via Browse
The system SHALL provide `kb-cli browse` using the shared `query_docs_meta` filter over `docs_meta` and `doc_tags` by `category`, `scenario`, `tags`, `owner`, and `status` (without `tag_type` or `include_needs_review` filtering), returning matching non-`deprecated` document summaries (without `tag_type`) and `generation_id` even when `graph_projection_state` is pending.

#### Scenario: Browsing published documents by category and tag
- **WHEN** the user runs `kb-cli browse --category code --tags auth --status published --json`
- **THEN** the CLI returns matching `docs` with `doc_id`, `title`, `category`, `scenario`, `summary`, `status`, `update_state`, `revision`, `owner`, and `updated_at` (without `tag_type`)

#### Scenario: Browse remains available when graph projection is pending
- **WHEN** `graph_projection_state` is pending and the user runs `kb-cli browse --category code --json`
- **THEN** `browse` succeeds and returns matching documents without raising `GRAPH_PROJECTION_PENDING`

### Requirement: Scoped Ripgrep Search
The system SHALL provide `kb-cli search <query>` that narrows candidates using the shared `query_docs_meta` filter (`category`, `scenario`, `tags`, `entity`, `related-to`, `status`, without `tag_type` or `include_needs_review`), resolves `--related-to` exclusively from `graph_edges` (`effective_state="active"` with non-`deprecated` document endpoints), trusts indexed `docs_meta.llm_processing_state`, and executes targeted `rg` (ripgrep) on candidate `doc.md` and current `extraction.md` files on disk.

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

### Requirement: Unified Needs-Review Visibility and Degraded Source Disclosure
The system SHALL expose all non-`deprecated` documents directly across `browse`, `search`, `fetch`, `expand`, and `codegraph` without `include_needs_review` query interception branches or `search.include_needs_review` config gating (retaining `governance.status` and `update_state` solely as secondary metadata), and SHALL populate `degraded_sources` in every read-only `--json` response.

#### Scenario: Zero hits with failed source reports degraded_sources
- **WHEN** `kb-cli search "nonexistent" --json` returns zero hits while a source in scope has `failed_count > 0`
- **THEN** `data.hits` is empty and `degraded_sources` lists the affected `source_id`, `failed_count`, `unsupported_count`, and `last_error`

#### Scenario: Non-deprecated document with needs_review state is returned by default
- **WHEN** a non-`deprecated` document has `update_state: "needs_review"` and a user runs `kb-cli browse --json` or `kb-cli search <query> --json`
- **THEN** the document is included in results without requiring an `--include-needs-review` flag

### Requirement: Multi-Mode Tag Filtering, Exclusion, Presets, and Symbol Matching
The system SHALL extend `kb-cli browse` and `kb-cli search` to accept `--tag-mode <all|any>` (defaulting to `search.default_tag_mode` in `kb-cli.yaml`, which defaults to `all`), `--exclude-tags <t1,t2>`, `--preset <name>` (expanding presets from `kb-cli.yaml` `search.presets` or `taxonomy.yaml` `tag_presets`), and `--include-symbols` (returning matching code symbols from `symbol_tags` in a top-level `symbols` array). All tag inputs SHALL be alias-normalized and deduplicated prior to SQLite filtering, and `--preset` filters SHALL always intersect with explicit `--tags`.

#### Scenario: Intersectional tag filtering with duplicate alias deduplication
- **WHEN** a user runs `kb-cli search "timeout" --preset ops --tags 运维,ops:config --tag-mode all --json`
- **THEN** the system resolves `preset=ops` and `运维` both to `role:ops`, deduplicates the required tag set to `{role:ops, ops:config}`, intersects candidates having both tags in `doc_tags`, and runs targeted `rg` only on those candidates

#### Scenario: Excluding tags and including symbol-level matches
- **WHEN** a user runs `kb-cli browse --tags role:ops --exclude-tags stage:deprecated --include-symbols --json`
- **THEN** the system excludes documents carrying `stage:deprecated`, includes `tags` (without `tag_type`) on returned `docs` items, and returns matching code symbols from `symbol_tags` in `symbols`

### Requirement: Read-only query index access
Queries SHALL read the existing index without applying schema migrations. An index query that requires a migration to run SHALL report `INDEX_NOT_READY` and direct the operator to `kb-cli index`. `tags facets` SHALL retain its `index_ready: false` result when the index is unavailable.

#### Scenario: Query against a legacy index
- **WHEN** the workspace index lacks a schema element required for indexed queries
- **THEN** a query fails without altering the index and an explicit indexing command can prepare it

### Requirement: Query input and archive boundaries
Search terms SHALL be passed to the search engine as patterns. Document identifiers SHALL identify exactly one document. The source lookup used by search and fetch SHALL exclude the unredacted workspace archive and continue to redact supported source code before returning it.

#### Scenario: Archived source referenced by document metadata
- **WHEN** a query tries to retrieve source content whose only available copy is under the workspace archive
- **THEN** search excludes that source content and raw fetch reports `FILE_NOT_FOUND`

#### Scenario: Search term starts with a hyphen
- **WHEN** a query uses a search pattern beginning with a hyphen
- **THEN** the engine treats it as the query pattern

### Requirement: Queries share relationship review decisions across clones
Graph projection and query results SHALL use the current decision map from `kb/edge-reviews.json`; before migration, a valid legacy file SHALL remain readable without modification. Results SHALL preserve each decision's review state, actor, timestamp, and reason, and a rebuild SHALL NOT discard current decisions.

#### Scenario: A committed decision appears in another clone
- **GIVEN** clone A rejects an edge and commits `kb/edge-reviews.json`
- **WHEN** clone B pulls the file and indexes the workspace
- **THEN** clone B reports the same edge as rejected with the same actor, timestamp, and reason

#### Scenario: Pending document details read legacy decisions without migrating
- **GIVEN** only a valid legacy `.kb-cli/edge-reviews.json` exists
- **AND** the index projection is pending
- **WHEN** `GET /api/docs/{doc_id}` is called
- **THEN** document details reflect the legacy decisions and neither path is modified

#### Scenario: Rebuilding preserves shared decisions
- **GIVEN** the canonical decision file contains confirmed and rejected edges
- **WHEN** `kb-cli index --rebuild` completes
- **THEN** both decisions and their actor metadata remain in the canonical file and graph results

#### Scenario: Token-authenticated Web review uses the shared principal
- **GIVEN** a review action is submitted through a token-authenticated Web server
- **WHEN** the decision is stored
- **THEN** its actor identifies the workspace shared principal and does not claim per-user attribution

### Requirement: Graph query arguments are validated

Graph CLI, HTTP, and MCP entry points SHALL reject invalid filters as structured errors. Time bounds SHALL use ISO 8601; offset-free values mean UTC, and equivalent instants SHALL select the same edges.

#### Scenario: An unknown direction is an error, not an empty graph

- **GIVEN** a document with one outgoing relationship
- **WHEN** `kb-cli graph doc:<doc_id> --direction sideways --json` is run
- **THEN** the exit code is `1` and `errors[0].code` is `INVALID_RELATION_DIRECTION`, the code that `search --relation-direction` uses
- **AND** `data` contains no `edges`

#### Scenario: Unknown states and unparseable times are rejected

- **WHEN** a graph query is given `--effective-state foo`, `--review-state nope`, `--since not-a-date`, or `--until not-a-date`
- **THEN** it fails with `INVALID_EFFECTIVE_STATE`, `INVALID_REVIEW_STATE`, or `INVALID_TIMESTAMP` respectively

#### Scenario: The HTTP and MCP entry points reject the same values

- **WHEN** `GET /api/knowledge/edges?direction=sideways` is called
- **THEN** the response is `400` with `detail.code` `INVALID_RELATION_DIRECTION`
- **WHEN** the MCP tool `kb_graph` is called with `direction: sideways`
- **THEN** the tool reports an error whose envelope equals the CLI envelope

#### Scenario: A path query reports an invalid filter it does not use

- **WHEN** `kb-cli graph doc:<doc_id> --depth 2 --since not-a-date --json` is run
- **THEN** the query fails with `INVALID_TIMESTAMP`, although a path query does not filter by time

#### Scenario: Time bounds in other ISO 8601 spellings

- **GIVEN** an edge whose `updated_at` is `2026-01-15T00:00:00Z`
- **WHEN** it is queried with `--since "2026-01-15 08:00:00+08:00"`
- **THEN** the edge is returned, because the bound denotes `2026-01-15T00:00:00Z`

### Requirement: Bounded path and edge queries disclose truncation

Path queries SHALL return shortest paths up to the requested budget and disclose truncation when the budget is reached; reaching depth alone is not truncation. Edge queries SHALL cap results at 5000 and disclose truncation. Queries SHALL scale with the requested neighbourhood rather than load the whole graph.

#### Scenario: A hub returns every direct edge

- **GIVEN** node S has five outgoing edges and the graph holds no other edge
- **WHEN** paths are queried from S with `--depth 1 --budget 5`
- **THEN** five paths are returned, one per direct edge
- **AND** `truncated` is `true` because the budget was reached
- **WHEN** the same query runs with `--budget 9`
- **THEN** the same five paths are returned and `truncated` is `false`

#### Scenario: A budget below the fan-out keeps the shortest paths

- **GIVEN** node S has five outgoing edges
- **WHEN** paths are queried from S with `--depth 3 --budget 3`
- **THEN** three one-edge paths are returned and `truncated` is `true`
- **AND** no discovered path is dropped in favour of a longer one

#### Scenario: Depth alone is not truncation

- **GIVEN** the chain S → A → B → C
- **WHEN** paths are queried from S with `--depth 1`
- **THEN** the path S → A is returned and `truncated` is `false`

#### Scenario: More matching edges than one SQL statement can enumerate

- **GIVEN** the index holds 32767 active edges with one evidence record each
- **WHEN** `GET /api/knowledge/edges` is called without filters
- **THEN** the response is `200` with 5000 edges and `truncated: true`

#### Scenario: Entry points return the same path structure

- **WHEN** the same path query runs through `kb-cli graph --depth`, `GET /api/knowledge/paths`, and the MCP tool `kb_graph`
- **THEN** each returns `paths`, `truncated`, and `degraded_sources`, with equal `paths` and `truncated`

### Requirement: Relationship queries agree across read-only interfaces

`kb-cli expand`, the document details API, `GET /api/graph`, `kb-cli graph`, and the knowledge endpoints SHALL derive a relationship's target resolution, review state, and effective state from the same rules, so that a relationship is reported by all of them or by none.

#### Scenario: A link target is deprecated

- **GIVEN** document A links to document B in its body and the relationship appears in every interface
- **WHEN** B is deprecated
- **THEN** the relationship is absent from document details, `expand`, `GET /api/graph`, and `kb-cli graph`
- **AND** a path query from A does not reach B

#### Scenario: A link target is deleted and restored

- **WHEN** B is removed from the index
- **THEN** the relationship is absent from every interface
- **WHEN** B is indexed again as an active document
- **THEN** the relationship reappears in every interface

#### Scenario: A link destination is ambiguous

- **GIVEN** two active documents are resolved from the source path that A's link points to
- **WHEN** the index refreshes
- **THEN** the link produces no relationship in any interface

#### Scenario: One relationship set for one document

- **GIVEN** a document with a confirmed, a rejected, and a body-derived relationship
- **WHEN** `expand`, `GET /api/docs/{doc_id}`, `GET /api/graph`, and `kb-cli graph` are queried for it with default filters
- **THEN** they report the same set of relationship type and target pairs

### Requirement: Relationship origin uses one vocabulary

The origin of a relationship SHALL be reported as `metadata` when it is stored in document metadata, as `markdown` for body links, and as `codegraph`, `extraction`, or `metadata_entity` for the remaining producers. Filters SHALL accept `editorial` as an alias of `metadata`. No interface SHALL report an origin value that another interface's filter rejects.

#### Scenario: Filter by the origin the interface displays

- **GIVEN** a manually added `depends_on` relationship from A to B
- **WHEN** `kb-cli graph doc:<A> --origin metadata --json` is run
- **THEN** the relationship is returned and its evidence reports `origin: metadata`
- **AND** `kb-cli graph doc:<A> --origin editorial`, `search --related-origin metadata`, `search --related-origin editorial`, and the `origin` parameter of `GET /api/knowledge/edges` return it as well
- **AND** document details report `origin: metadata` for the same relationship

### Requirement: Rejected relationships are hidden unless explicitly requested

After a relationship is rejected, `kb-cli expand`, the document details API, `GET /api/graph`, `search --related-to`, and `kb-cli graph` SHALL NOT report it by default. `expand --include-rejected` (CLI and MCP), the `include_rejected` parameter of the document details API, and `kb-cli graph --effective-state rejected|any` SHALL report it with its review state.

#### Scenario: A rejected relationship disappears from every entry point

- **GIVEN** A has a `depends_on` relationship to B that was rejected
- **WHEN** `kb-cli expand <A>`, `GET /api/docs/<A>`, `GET /api/graph`, `search --related-to <A>` with and without a relationship type, and `kb-cli graph doc:<A>` are called with defaults
- **THEN** none of them reports the relationship

#### Scenario: A rejected relationship is available on request

- **WHEN** `kb-cli expand <A> --include-rejected`, `GET /api/docs/<A>?include_rejected=true`, or `kb-cli graph doc:<A> --effective-state rejected` is called
- **THEN** the relationship is reported with `review_state: rejected`

#### Scenario: Nothing is hidden while the projection is pending

- **GIVEN** the index was migrated by a newer version and has not been reindexed
- **WHEN** document details or `expand` are requested
- **THEN** relationships without a stored rejection are still reported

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
