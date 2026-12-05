## ADDED Requirements

### Requirement: Registered Parser Support During CodeGraph Rebuild

CodeGraph SHALL use the public parser interface to recover symbols and edges from available source when no matching staged output exists.

#### Scenario: Staging has been removed

- **WHEN** a supported code document was indexed using a registered parser and its source is available
- **THEN** a full rebuild reconstructs its symbols and edges without staging
