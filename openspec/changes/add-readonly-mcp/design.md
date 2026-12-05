# Design

## Context

The eight Agent queries already use Typer declarations, shared workspace locking, and a JSON response envelope. `kb-cli` supports Python 3.10. Source-backed code queries already redact text before returning it.

## Goals

Keep the CLI as the source of tool input metadata and execution semantics. Provide a stdio entry point through an optional SDK extra.

## Decisions

- List the eight allowed commands explicitly. Generate each tool schema from its Typer command declaration, including defaults and help. Keep root and JSON mode under the adapter's control.
- Execute each call with the same interpreter and the existing CLI module using an argument vector. Return the CLI envelope unchanged and derive the MCP error bit from the envelope. This preserves CLI parsing, locks, and domain errors without maintaining a second query dispatcher.
- Use the official Python SDK 1.x as an optional extra. Its Python 3.10 support keeps the same runtime range for both interfaces.
- Fix query boundaries in shared code. Bind ripgrep patterns as data, constrain document lookup to exact identifiers, enforce the archive restriction on source-backed queries, and use a read-only query connection. Index migrations remain available during explicit indexing.

## Risks and Trade-offs

- Each MCP call launches a CLI process. This trades startup time for direct execution parity and isolates CLI output from the MCP protocol stream.
- A later CLI parameter type outside the adapter's supported scalar types requires a corresponding schema mapping. Discovery must fail clearly for an unsupported declaration, and parity tests cover the existing tool surface.

## Migration Plan

Install the optional extra and configure the host with the workspace root. A legacy index is prepared using the existing `kb-cli index` command.
