## ADDED Requirements

### Requirement: A schema migration announces the pending graph projection

Migration SHALL mark an unbuilt graph projection pending. Until indexing completes, graph queries SHALL return `GRAPH_PROJECTION_PENDING` with `kb-cli index` as the remedy. Document details SHALL use stored relationships and review decisions; relationship writes SHALL complete projection first.

#### Scenario: An upgraded workspace is read before it is reindexed

- **GIVEN** an index built by an earlier version that contains a confirmed relationship
- **WHEN** `GET /api/docs/{doc_id}` is called before `kb-cli index`
- **THEN** the relationship is reported as `confirmed`
- **AND** `kb-cli graph doc:<doc_id>` fails with `GRAPH_PROJECTION_PENDING` and a message that names `kb-cli index`

#### Scenario: A relationship is deleted before the workspace is reindexed

- **WHEN** the confirmed relationship is withdrawn through `POST /api/knowledge/edges` before `kb-cli index`
- **THEN** the request succeeds and document details no longer report the relationship

#### Scenario: Reindexing clears the pending state

- **WHEN** `kb-cli index` runs
- **THEN** graph queries return the projected edges and no longer report `GRAPH_PROJECTION_PENDING`

#### Scenario: An index that was migrated by an earlier build is recognised

- **GIVEN** an index whose graph tables exist but are empty while stored relationships exist, and that carries no projection state
- **WHEN** a graph query runs
- **THEN** it reports `GRAPH_PROJECTION_PENDING` until the next index run
