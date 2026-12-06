# Spec Delta

## ADDED Requirements

### Requirement: Relationship review decisions are shared knowledge-base data
The system SHALL persist current edge review decisions at `kb/edge-reviews.json` and SHALL migrate a valid legacy `.kb-cli/edge-reviews.json` under the exclusive workspace lock when indexing or a review write first needs the shared store. The canonical file SHALL take precedence when both paths exist.

#### Scenario: First index migrates a valid legacy file
- **GIVEN** a valid legacy decision file exists and `kb/edge-reviews.json` does not
- **WHEN** an index run starts under the exclusive workspace lock
- **THEN** the canonical file is written atomically with the same decisions, and a later rebuild preserves them

#### Scenario: First review write migrates a valid legacy file
- **GIVEN** a valid legacy decision file exists and the canonical file does not
- **WHEN** a review or rejection is written under the exclusive workspace lock
- **THEN** the existing decisions are present in the canonical file before the new decision is applied

#### Scenario: Canonical file wins when both paths exist
- **GIVEN** both files exist with different valid decisions
- **WHEN** the index or review API reads the decisions
- **THEN** it uses the canonical decisions and leaves the legacy file unchanged

#### Scenario: Corrupt legacy file is not migrated
- **GIVEN** the canonical file is absent and the legacy file is corrupt
- **WHEN** indexing reads review decisions or a review write is attempted
- **THEN** the legacy bytes are preserved, no canonical decision file is written from them, and the existing corruption warning or write error is reported

#### Scenario: Corrupt canonical file remains authoritative
- **GIVEN** the canonical file exists but is corrupt, with or without a legacy file
- **WHEN** a review write is attempted
- **THEN** the write fails with `EDGE_REVIEWS_CORRUPT`, preserves the canonical bytes, and does not replace them with legacy decisions

#### Scenario: Canonical review file is tracked by default
- **WHEN** a newly initialized workspace checks `kb/edge-reviews.json` against the generated ignore rules
- **THEN** the path is not ignored
