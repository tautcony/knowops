## Purpose

Defines stable IDs, current relationship evidence, current review decisions, and effective state in the unified SQLite graph projection.

## ADDED Requirements

### Requirement: Stable identities for graph nodes and edges

The system SHALL use stable IDs for indexed documents, code symbols, entities, and directed edges. A document edge ID SHALL be derived from its source node, predicate, and target node.

#### Scenario: Multiple evidence items support one edge

- **GIVEN** two Markdown links and a metadata relation support the same document relationship
- **WHEN** the graph projection is built
- **THEN** one stable edge retains the distinct evidence items and their origins

#### Scenario: A document moves without changing identity

- **GIVEN** an indexed document is renamed while retaining its `doc_id`
- **WHEN** the index refreshes its relationships
- **THEN** its graph node ID and unaffected edge IDs remain stable

### Requirement: Preserve current evidence provenance

The system SHALL expose known evidence origin, producer, source revision, locator, and recorded time. It SHALL leave unknown source metadata unset.

#### Scenario: Markdown and metadata evidence coexist

- **GIVEN** a Markdown body link and a metadata relation share the same endpoints and predicate
- **WHEN** the edge is queried
- **THEN** the result contains the evidence from both origins with their respective locations

### Requirement: Share the latest manual review decision

The system SHALL store the current review state, actor, timestamp, and optional reason in `kb/edge-reviews.json`, keyed by stable edge ID. The decision SHALL persist across index rebuilds. The map SHALL retain only the latest decision per edge.

#### Scenario: A review survives index rebuild

- **GIVEN** an edge decision has been saved with an actor, timestamp, and reason
- **WHEN** the graph projection is rebuilt
- **THEN** the edge query returns the same decision metadata

#### Scenario: A token-authenticated Web decision uses a shared principal

- **GIVEN** a review is submitted through a token-authenticated Web server
- **WHEN** the decision is stored
- **THEN** its actor identifies the workspace shared principal and does not claim per-user attribution

### Requirement: Track resolution, review, and effective state separately

The system SHALL represent resolution state, review state, and effective visibility independently. A rejected edge SHALL not appear in default active results.

#### Scenario: An unresolved edge is not active

- **GIVEN** an edge has unresolved endpoints and review state `draft`
- **WHEN** a default active-edge query runs
- **THEN** the edge is excluded from active traversal but remains available to unresolved-edge queries

#### Scenario: A rejected edge is available on explicit request

- **GIVEN** an edge has review state `rejected`
- **WHEN** a caller requests rejected edges
- **THEN** the edge is returned with its current reason when present

### Requirement: Keep draft review optional

New resolved edges SHALL use review state `draft`. The workspace setting `graph.allow_draft_unlock` SHALL gate only a transition from draft to confirmed.

#### Scenario: Disabling review does not hide a draft

- **GIVEN** `graph.allow_draft_unlock` is false
- **WHEN** an editor attempts to confirm a draft edge
- **THEN** the transition is rejected and the draft remains visible and traversable

### Requirement: Use known edge update times for filtering

The system SHALL derive edge `updated_at` from known evidence or the current review decision. It SHALL leave the value null when no timestamp is known, and time filters SHALL exclude edges with a null value.

#### Scenario: A review decision supplies the edge update time

- **GIVEN** an edge has no timestamped evidence and a review decision is stored
- **WHEN** the edge is queried
- **THEN** its `updated_at` reflects the current decision time
