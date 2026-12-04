## ADDED Requirements

### Requirement: Index Extraction Reference Dependencies

The index SHALL project cited reference dependencies and base fingerprints from committed document records. Incremental indexing SHALL refresh the extraction state of direct dependents when a reference's base fingerprint or availability changes. A full rebuild SHALL derive equivalent states from the committed documents.

#### Scenario: A reference changes during an incremental update

- **GIVEN** documents A and C both exist in the index, and only A's last applied extraction cites B
- **WHEN** an incremental index update changes B's base fingerprint or records its deprecation or removal
- **THEN** A's derived extraction state is refreshed before export, including when B is the only document reindexed
- **AND** C's state is unaffected by B's change

#### Scenario: A dependency is transitive

- **GIVEN** A cites B's base and B cites C's base
- **WHEN** C changes and B's committed base stays the same
- **THEN** B becomes stale and that change to B's extraction state alone does not invalidate A

#### Scenario: A full rebuild encounters documents in a different order

- **WHEN** the index is rebuilt with the dependent document processed before its cited reference
- **THEN** the exported extraction state matches the result of incremental indexing over the same committed documents
