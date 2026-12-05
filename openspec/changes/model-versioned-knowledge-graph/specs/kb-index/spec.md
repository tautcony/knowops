## ADDED Requirements

### Requirement: Rebuild a consistent knowledge graph publication

The system SHALL persist graph history in versioned workspace files and derive SQLite nodes, edges, evidence, and history lookup tables from the committed publication. Readers SHALL observe data from a consistent publication. Reindexing identical inputs SHALL preserve graph revisions and recorded change times.

#### Scenario: The graph index is rebuilt from published files

- **GIVEN** a workspace contains committed redacted node versions, evidence and editorial decisions
- **WHEN** its SQLite index is deleted and rebuilt
- **THEN** graph identities, effective state, revision history and actor attribution match the previous query results

#### Scenario: Publication is interrupted before its index becomes available

- **WHEN** a writer stops after recording a publication and before finishing its SQLite projection
- **THEN** a read returns one consistent publication or a retryable index availability state
- **AND** recovery can finish the projection without adding duplicate knowledge revisions
