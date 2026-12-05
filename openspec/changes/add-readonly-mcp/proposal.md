# Proposal

## Why

MCP hosts need discoverable knowledge tools they can invoke without constructing shell commands. Deriving the tools from the existing query CLI keeps the same retrieval behavior and evidence contract across both interfaces.

## What Changes

- Add an optional local stdio MCP server bound to one workspace, with the same eight operations as the CLI's read-only Agent allowlist.
- Derive tool inputs and defaults from the CLI and return its JSON envelopes, including revision errors and degraded sources.
- Keep indexed queries read-only, and enforce literal search arguments and the archive boundary in the shared query path.

## Capabilities

### New Capabilities

- `kb-mcp`: Local MCP transport for the KB query CLI.

### Modified Capabilities

- `kb-query`: Prevent schema migrations and archive access through query operations.

## Impact

Adds an optional MCP Python SDK dependency and a `kb-cli mcp` command. Affects query input handling and read-only index connections, usage documentation, and CLI-to-MCP integration tests.
