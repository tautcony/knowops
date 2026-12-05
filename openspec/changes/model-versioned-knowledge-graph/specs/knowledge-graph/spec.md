## Purpose

Defines stable knowledge nodes and typed relationships, their independently verifiable evidence, editorial decisions, and versioned publication.

## ADDED Requirements

### Requirement: Stable identities for nodes and edges

The system SHALL assign stable IDs to registered knowledge nodes and directed edges. A relationship type SHALL define allowed endpoint types, direction, and any context that participates in identity. Evidence provenance and source revisions SHALL be independent of edge identity.

#### Scenario: Repeated evidence supports one edge

- **GIVEN** a document links to the same target in multiple places and an editor adds supporting evidence
- **WHEN** the knowledge graph is published
- **THEN** one edge has stable identity and retains every distinct supporting location and editorial contribution

#### Scenario: A known document moves

- **GIVEN** a verified rename preserves the source document's identity
- **WHEN** the source and its evidence are updated to point at the new location
- **THEN** incident edges retain their identifiers and queries cite the updated locations

### Requirement: Versioned evidence and editorial decisions

The system SHALL record evidence origin, producer, source version, and a verifiable locator for each evidence record. Editorial changes SHALL record their actor or known identity source, time, and expected object revision. Reasons are optional. Unknown legacy values SHALL remain unknown.

#### Scenario: An editor withdraws one supporting record

- **GIVEN** a published edge has both Markdown and editorial support
- **WHEN** the editor withdraws the editorial record
- **THEN** the edge remains effective through its Markdown evidence
- **AND** history identifies the withdrawn contribution, its actor and time, and both versions of the edge

#### Scenario: Two editors act on the same edge version

- **WHEN** the losing edit submits a superseded edge revision
- **THEN** the system returns the current revision as a conflict and records no change for the rejected write

### Requirement: Relationship resolution and effective state

The system SHALL track target resolution, editorial review, and effective visibility independently. A producer update SHALL supersede evidence within its completed scope. An incomplete or failed scan SHALL retain previously published evidence and report degradation.

#### Scenario: An unresolved target later becomes unique

- **GIVEN** the publisher has recorded a Markdown reference to an unavailable or ambiguous target
- **WHEN** exactly one active target is established
- **THEN** the edge can be published with a link to the original evidence

#### Scenario: A reviewed edge keeps its review state through evidence refresh

- **GIVEN** an edge has been explicitly marked confirmed
- **WHEN** a producer publishes a new revision of its supporting evidence
- **THEN** the edge remains confirmed and the evidence revision change remains visible in history

### Requirement: Draft review is optional

New resolved edges SHALL begin in the `draft` review state. Draft edges with valid endpoints SHALL remain available to default queries and traversal.

#### Scenario: A new resolved edge is usable while still draft

- **GIVEN** a newly published edge has resolved endpoints and review state `draft`
- **WHEN** a default graph query or bounded path query runs
- **THEN** the edge remains available for traversal and filtering
- **AND** its review state remains `draft` until an explicit review action

### Requirement: Workspace can disable draft review

The workspace setting `graph.allow_draft_unlock` SHALL default to true and SHALL gate only the transition from draft to confirmed. A disabled setting SHALL leave the edge visible and usable. Existing confirmed metadata SHALL remain confirmed after migration.

#### Scenario: Draft review can be disabled without hiding the edge

- **GIVEN** `graph.allow_draft_unlock` is false
- **WHEN** an editor requests the draft-to-confirmed review transition
- **THEN** the write is rejected and the draft remains visible and traversable

### Requirement: Traceable node and edge changes

The system SHALL maintain separate node content and adjacency revisions, edge revisions, and a publication identifier. A publication SHALL identify each changed edge and its affected endpoints.

#### Scenario: An edge changes independently of node content

- **WHEN** a supported relation is withdrawn without editing either endpoint's content
- **THEN** both endpoint adjacency views show the change
- **AND** their content revisions remain stable
- **AND** a query of the earlier publication returns the earlier edge and evidence

### Requirement: Edge updates have distinct timestamps

Edge `updated_at` SHALL advance when evidence or editorial state changes, remain stable for unchanged reindexing, and support time filtering. Source time, recording time, and known domain validity SHALL be queryable as distinct concepts.

#### Scenario: Edge update time follows a relation change

- **GIVEN** an edge has a published `updated_at` value
- **WHEN** its evidence or editorial review state changes
- **THEN** `updated_at` advances and can be used to filter the changed edge

### Requirement: Publications reuse immutable records

New publications SHALL use content-addressed node and edge records plus a manifest of references. Readers SHALL continue to load schema-version-1 full snapshots.

#### Scenario: A deleted SQLite index rebuilds from publication objects

- **WHEN** SQLite is removed and the graph projection is rebuilt
- **THEN** the current manifest and its referenced node and edge records reconstruct the same publication

### Requirement: Historical body content is resolvable

Historical Markdown evidence SHALL point to a content-addressed redacted body revision that remains available after the current body changes.

#### Scenario: A historical locator resolves its body

- **GIVEN** a Markdown evidence locator references a published redacted body revision
- **WHEN** a caller requests the content by its hash
- **THEN** the earlier redacted body is returned and its hash is verified
