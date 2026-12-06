## ADDED Requirements

### Requirement: Query current relationships consistently

The system SHALL use the current SQLite graph projection for supported CLI, Web, and MCP relationship queries. Queries SHALL filter by node, direction, predicate, evidence origin, review/effective state, actor, and known edge update time where the interface exposes those filters.

#### Scenario: Equivalent edge filters return the current edge

- **GIVEN** an active edge with metadata evidence
- **WHEN** a caller queries it by node and origin through the CLI or Web API
- **THEN** the result identifies the same edge and evidence origin

#### Scenario: A time bound does not match an edge with unknown time

- **GIVEN** an edge has no `updated_at` value
- **WHEN** a caller applies a `since` or `until` filter
- **THEN** the edge is excluded from that time-filtered result

### Requirement: Scope document search by relationships

The system SHALL support relationship conditions for document search. Each returned hit under a relationship filter SHALL include its matching `relationship_paths`; responses SHALL expose degraded-source information.

#### Scenario: Search hits include their supporting relationship path

- **GIVEN** a matching document has an active edge to the requested related document
- **WHEN** a caller searches with a relationship condition
- **THEN** the hit includes the matching edge and its evidence in `relationship_paths`

### Requirement: Draft edges remain traversable

The system SHALL include resolved draft edges in default active graph queries and relationship traversal.

#### Scenario: A draft edge is returned by default traversal

- **GIVEN** a resolved edge has review state `draft`
- **WHEN** a default active-edge query runs
- **THEN** the edge is available for traversal and retains review state `draft`

### Requirement: Rejected edges require explicit inclusion

The system SHALL exclude rejected edges from default graph, expansion, document detail, and relationship-constrained search results. Supported interfaces SHALL expose rejected edges when explicitly requested.

#### Scenario: A rejected edge is hidden by default and shown on request

- **GIVEN** an edge has effective state `rejected`
- **WHEN** a caller queries default results and then requests rejected edges explicitly
- **THEN** the default result omits the edge and the explicit result includes its current reason

### Requirement: Bounded graph queries report truncation

The system SHALL bound edge and path results and SHALL set `truncated` when a result limit is reached.

#### Scenario: A path result reaches its budget

- **GIVEN** more paths match than the caller's path budget
- **WHEN** the bounded query returns its results
- **THEN** it returns no more than the budget and sets `truncated` to true
