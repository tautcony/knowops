## ADDED Requirements

### Requirement: Rebuild the current knowledge graph projection

The system SHALL derive SQLite graph nodes, edges, and evidence from indexed workspace content and current edge review decisions. Reindexing unchanged inputs SHALL preserve stable graph IDs and current decision metadata.

#### Scenario: A deleted index is rebuilt from workspace content

- **GIVEN** indexed documents, CodeGraph data, and `kb/edge-reviews.json` are available
- **WHEN** the SQLite index is deleted and rebuilt
- **THEN** the graph reports the same stable edge IDs, current review states, actors, timestamps, and reasons

#### Scenario: A shared decision appears after a clone pulls it

- **GIVEN** clone A commits a decision in `kb/edge-reviews.json`
- **WHEN** clone B pulls the file and runs `kb-cli index`
- **THEN** clone B reports the same current decision and its actor, timestamp, and reason

### Requirement: Migrate legacy edge review decisions

The system SHALL migrate a valid `.kb-cli/edge-reviews.json` to `kb/edge-reviews.json` during indexing or a review write while holding the existing exclusive workspace lock. The canonical file SHALL take precedence when both paths exist.

#### Scenario: A valid legacy map is migrated once

- **GIVEN** a valid legacy review map exists and no canonical map exists
- **WHEN** indexing or a review write starts
- **THEN** the canonical map is written atomically before the legacy path is removed

#### Scenario: Corrupt review data is preserved

- **GIVEN** the selected canonical or legacy review file is corrupt
- **WHEN** indexing reads it or a review write is attempted
- **THEN** indexing reports a warning, review writes fail with `EDGE_REVIEWS_CORRUPT`, and the corrupt bytes are not overwritten

### Requirement: Keep graph readiness explicit during migration

The system SHALL identify a graph projection that requires an index run and SHALL distinguish it from a valid projected empty graph.

#### Scenario: A pending projection is refreshed by index

- **GIVEN** a legacy index has stored relationships but no ready graph projection
- **WHEN** `kb-cli index` completes
- **THEN** graph queries use the refreshed SQLite projection
