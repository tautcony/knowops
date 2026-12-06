# codegraph Specification

## Purpose

Extracts multi-language code symbols and static call, inheritance, table, and config dependency edges into SQLite and exposes structured codegraph queries.

## Requirements

### Requirement: Multi-Language CodeGraph Symbol Extraction
The system SHALL parse `code` category sources (`java`, `sql`, `shell`, `db_pkg_prc`) during `ingest` to extract `code_symbols` (`class`, `interface`, `method`, `function`, `procedure`, `package`, `table`, `script`) with overload-safe `symbol_id` (`<repo_id>::<qualified_name>(<param_types>)`), `lang`, `commit_sha`, `file_path`, `start_line`, and `end_line`.

#### Scenario: Overloaded Java methods and PL/SQL package procedures receive distinct symbol IDs
- **WHEN** `kb-cli ingest` processes a Java class with overloaded `sign(...)` methods and a `db_pkg_prc` file defining `PKG_BATCH_SETTLE.RUN_DAILY`
- **THEN** `code_symbols` stores distinct rows differentiated by parameter types for Java overloads and `package`/`procedure` kinds for PL/SQL

### Requirement: Call, Inheritance, Table, and Config Edge Extraction
The system SHALL extract static `code_edges` (`calls`, `implements`, `extends`, `imports`, `reads_table`, `writes_table`, `uses_config`) across `java`, `sql`, `shell`, and `plsql` sources, recording `resolution_status` (`resolved` or `unresolved`), `commit_sha`, `file_path`, `line_no`, and `col_no`.

#### Scenario: Extracting call, table read/write, and config edges
- **WHEN** Java methods call other methods, SQL/PLSQL statements read or write tables, or Shell scripts/Java classes reference config keys
- **THEN** `code_edges` records the corresponding `calls`, `reads_table`, `writes_table`, and `uses_config` edges with exact `line_no` and `col_no`

### Requirement: Repo-Scoped Transactional CodeGraph Rebuild
The system SHALL rebuild `code_symbols` and `code_edges` for a `repo_id` inside a single SQLite transaction during `kb-cli index` so stale `resolved` edges from modified or deleted files are never left behind.

#### Scenario: Removing a called symbol updates caller edge to unresolved
- **WHEN** a target method or procedure is removed and `repo_id` is re-indexed
- **THEN** the caller edge in `code_edges` is updated to `resolution_status: unresolved`

### Requirement: Structured CodeGraph Query Command
The system SHALL provide `kb-cli codegraph <symbol_or_query> [--mode symbol|callers|callees|refs|tables|config] [--repo <id>] [--lang java|sql|shell|plsql] [--depth 2]` returning matching `symbols` and `edges`, or `CODEGRAPH_NOT_READY` when `sources/git/` has not been synced.

#### Scenario: Querying callers, table readers/writers, and config consumers
- **WHEN** the user runs `kb-cli codegraph <target> --mode callers|tables|config --json`
- **THEN** the response returns matching `symbols` and `edges` across all indexed languages (or filtered by `--lang`) with `resolution_status`, `commit_sha`, `file_path`, `line_no`, and `col_no`

#### Scenario: CodeGraph queried before Git source sync
- **WHEN** `kb-cli codegraph "Foo" --json` runs on a workspace with no `code_symbols` built from `sources/git/`
- **THEN** the CLI returns error code `CODEGRAPH_NOT_READY` without breaking `browse` or `search`

### Requirement: Registered Parser Support During CodeGraph Rebuild

CodeGraph SHALL use the public parser interface to recover symbols and edges from available source when no matching staged output exists.

#### Scenario: Staging has been removed

- **WHEN** a supported code document was indexed using a registered parser and its source is available
- **THEN** a full rebuild reconstructs its symbols and edges without staging
