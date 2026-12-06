# Tasks

## Delivered Current-Graph Scope

- [x] 1.1 Use stable document, symbol, entity, and directed edge IDs in the current graph projection; retain distinct evidence for each producer and locator.
- [x] 1.2 Store only the current review decision by edge ID in `kb/edge-reviews.json`; migrate a valid legacy file under the existing exclusive workspace lock and preserve fail-closed corruption handling.
- [x] 1.3 Keep `graph_nodes`, `graph_edges`, and `graph_evidence` as derived SQLite tables rebuilt from workspace documents, indexed CodeGraph data, and current review decisions.
- [x] 2.1 Expose current relationship and evidence queries through CLI, Web, and MCP with direction, origin, review/effective state, actor, and supported time filters.
- [x] 2.2 Keep draft edges available to default traversal, hide rejected edges by default, and provide explicit rejected-edge views.
- [x] 2.3 Return per-hit `relationship_paths` for relationship-scoped search and preserve `degraded_sources` in the response envelope/API payload.
- [x] 2.4 Verify Markdown, metadata, CodeGraph, entity, and extraction evidence behavior through the related change's tests and rebuild cases.

## Deferred: Historical Graph and Publication Features

- [ ] Deferred 3.1 Add an immutable publication manifest and content-addressed node/edge/evidence records. This is not implemented; the current SQLite graph is derived from workspace files.
- [ ] Deferred 3.2 Add node adjacency revisions, edge revisions, publication IDs, and an append-only review event history. Current document revisions are used for write concurrency; the review map keeps only the latest decision.
- [ ] Deferred 3.3 Add historical Markdown body storage and a content-hash resolver. Current evidence points to current indexed source locations only.
- [ ] Deferred 3.4 Add publication/snapshot comparison and historical edge queries. Current CLI, Web, and MCP query the current projection only.
