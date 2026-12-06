## ADDED Requirements

### Requirement: Valid Parser Routes and Unit Identities

Ingest SHALL reject unknown configured parsers and invalid or duplicate unit keys before staging a source. Each write SHALL record an explicit render mode, and normalize SHALL continue reading historical staged payloads.

#### Scenario: Parse configuration or unit identity is invalid

- **WHEN** a source selects an unregistered parser or returns multiple units with the same key
- **THEN** ingest reports a parsing failure and preserves previously committed documents

### Requirement: Reconcile Documents Across Split Shape Changes

Ingest SHALL retire inactive representations and preserve existing identities for matching source keys, including when run in parallel chunks.

#### Scenario: A previously split workbook has one remaining non-empty worksheet

- **WHEN** the workbook is parsed successfully again
- **THEN** the remaining worksheet retains its existing child identity and removed child documents are deprecated
