# Spec Delta

## ADDED Requirements

### Requirement: Read-only query index access
Queries SHALL read the existing index without applying schema migrations. An index query that requires a migration to run SHALL report `INDEX_NOT_READY` and direct the operator to `kb-cli index`. `tags facets` SHALL retain its `index_ready: false` result when the index is unavailable.

#### Scenario: Query against a legacy index
- **WHEN** the workspace index lacks a schema element required for indexed queries
- **THEN** a query fails without altering the index and an explicit indexing command can prepare it

### Requirement: Query input and archive boundaries
Search terms SHALL be passed to the search engine as patterns. Document identifiers SHALL identify exactly one document. The source lookup used by search and fetch SHALL exclude the unredacted workspace archive and continue to redact supported source code before returning it.

#### Scenario: Archived source referenced by document metadata
- **WHEN** a query tries to retrieve source content whose only available copy is under the workspace archive
- **THEN** search excludes that source content and raw fetch reports `FILE_NOT_FOUND`

#### Scenario: Search term starts with a hyphen
- **WHEN** a query uses a search pattern beginning with a hyphen
- **THEN** the engine treats it as the query pattern
