# Proposal

## Why

Documents, Markdown links, CodeGraph edges, extraction references, and editorial relationships are indexed through different producers. Callers need a shared view of stable relationship IDs, evidence, review state, and the current effective state. Review decisions must also survive index rebuilds and move with a cloned knowledge base.

## What Changes

- Project document, symbol, entity, and relationship nodes into the unified graph tables in `kb/index/index.sqlite`.
- Preserve distinct evidence for each source of a relationship and use stable directed edge IDs.
- Store the current manual review decision for each edge in the shared `kb/edge-reviews.json` file. Migrate the older `.kb-cli/edge-reviews.json` on index or review write.
- Use the same current projection for graph queries, relationship-constrained search, document details, `expand`, Web, and MCP.
- Keep SQLite as derived query data. Rebuild it from `kb/docs`, indexed CodeGraph data, and current review decisions.

## Capabilities

### New Capabilities

- `knowledge-graph` defines stable graph IDs, evidence provenance, current review decisions, and current effective state.

### Modified Capabilities

- `kb-index` builds and rebuilds the unified graph projection.
- `kb-query` filters and traverses the current graph across supported read-only interfaces.

## Impact

This change covers current graph identity, evidence, review decisions, queries, and rebuild behavior. It does not add a publication ledger, immutable event history, past-state comparison, or historical-body resolver. Manual decisions retain only the latest state per edge, including actor, timestamp, and optional reason.
