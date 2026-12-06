# Spec Delta

## ADDED Requirements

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
