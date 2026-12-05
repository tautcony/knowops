## ADDED Requirements

### Requirement: Search and filter by typed relationships

The system SHALL provide consistent relationship queries across read-only interfaces. Queries SHALL support edge type and direction, endpoint filters, evidence origin, effective or review state, editorial actor, edge update time, and publication. Document search SHALL be able to use a relationship filter to scope text search.

#### Scenario: A document search is narrowed by relation origin

- **GIVEN** some documents are linked to a requirement through Markdown and others only through a suggestion
- **WHEN** a user searches for a phrase along incoming Markdown references to that requirement
- **THEN** text search is restricted to documents satisfying that edge filter
- **AND** each hit includes the evidence path and the version of the publication queried

### Requirement: Draft edges stay available to queries

Draft review state SHALL remain queryable and SHALL NOT exclude otherwise resolved edges from default active traversal.

#### Scenario: A draft remains available to path queries

- **GIVEN** an edge has valid endpoints and review state `draft`
- **WHEN** a default path query traverses an active edge
- **THEN** the draft edge can appear in the returned path

### Requirement: Historical body content is resolvable

Historical Markdown evidence SHALL expose a read-only resolver for its content-addressed redacted body revision.

#### Scenario: A historical locator resolves its body

- **GIVEN** a Markdown evidence locator references a published redacted body revision
- **WHEN** a caller requests the content by its hash
- **THEN** the earlier redacted body is returned and its hash is verified

### Requirement: Explain typed paths and history within a bounded search

The system SHALL return ordered paths of node IDs, typed edge IDs and supporting evidence locators. Traversal SHALL honor the requested directions, visibility and a bounded search budget. Results SHALL disclose truncation and affected degraded sources when applicable.

#### Scenario: A user follows a requirement to a data-table writer

- **WHEN** a query follows approved implementation relations and resolved code relations toward its write targets
- **THEN** it returns bounded, directed paths with citations to the requirement, implementation, and recorded write locations

#### Scenario: A user compares two publications

- **WHEN** a user asks how the neighborhood of a node changed between two available publications
- **THEN** the system identifies added, changed or withdrawn edges with supporting evidence and editorial changes at their respective versions
