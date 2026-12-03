# codegraph-cross-lang-deepening Specification

## Purpose

Deepens static codegraph analysis with cross-language call/reference resolution and incremental dependency-graph edge invalidation.

## Requirements

### Requirement: Cross-Language Call and Reference Resolution
The system SHALL resolve cross-language invocation and reference edges across `shell`, `java`, `sql`, and `plsql` (`db_pkg_prc`) within and across synced repositories (such as Shell invoking Java classes or SQL/PLSQL scripts, and Java DAO/JDBC calls invoking stored procedures or referencing tables).

#### Scenario: Shell script invoking PL/SQL procedure resolves across languages
- **WHEN** a Shell batch script invokes `PKG_BATCH_SETTLE.RUN_DAILY` via `sqlplus` and both repositories are indexed
- **THEN** the `calls` edge in `code_edges` resolves `target_symbol_id` to the `plsql` procedure symbol with `resolution_status: resolved`

### Requirement: Incremental Dependency-Graph Invalidation
The system SHALL support incremental dependency-graph invalidation during `kb-cli index` so modifying a file only re-resolves affected caller/callee edges instead of rebuilding every repository from scratch.

#### Scenario: Updating a callee re-resolves only dependent edges
- **WHEN** a single procedure signature changes in a large repository
- **THEN** only the modified file's symbols and incoming/outgoing dependent edges are re-evaluated while unrelated symbols remain intact
