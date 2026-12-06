# kb-mcp Specification

## Purpose

Expose the knowledge base query CLI to local MCP hosts through discoverable tools and structured results.

## Requirements

### Requirement: Workspace-bound read-only tools
The system SHALL provide an optional local stdio MCP server that serves one startup-selected workspace. Its tools SHALL correspond to `browse`, `search`, `fetch`, `expand`, `codegraph`, `tags list`, `tags facets`, and `source status`. Tool calls SHALL accept only the corresponding CLI query parameters, excluding workspace and output flags.

#### Scenario: Discover query operations
- **WHEN** a host lists tools after starting the server for an initialized workspace
- **THEN** it receives the eight tools with the query parameter types, required inputs, and defaults of the corresponding CLI commands

#### Scenario: Workspace override is rejected
- **WHEN** a client supplies a workspace path as a tool argument
- **THEN** the server rejects the call before running a query

### Requirement: CLI query result parity
For equivalent query arguments, each tool SHALL return the corresponding CLI JSON envelope as structured and text content. A failed CLI query SHALL also be identified as an MCP tool error.

#### Scenario: Fetch a search hit after an update
- **WHEN** the document revision changes between an MCP search and a fetch using the hit's revision
- **THEN** the tool returns a failed envelope with `REVISION_MISMATCH` and `current_revision`, matching the CLI

#### Scenario: Zero hits with a degraded source
- **WHEN** a tool query returns zero hits and a source is degraded
- **THEN** the successful envelope retains the same `degraded_sources` as the CLI
