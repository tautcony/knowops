## ADDED Requirements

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
