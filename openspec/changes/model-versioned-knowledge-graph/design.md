# Relationship Graph Design

## Context

The current implementation combines document relations, Markdown links, CodeGraph edges, extraction evidence, and editorial decisions in a SQLite graph projection. The projection is derived from committed workspace content and can be rebuilt. The canonical review map is `kb/edge-reviews.json`; an older `.kb-cli/edge-reviews.json` map is read until the first index or review write migrates it.

## Goals and Non-Goals

**Goals**

- Give nodes and directed edges stable IDs across index refreshes.
- Preserve evidence from multiple origins on the same semantic edge.
- Apply one current review decision consistently across supported query surfaces.
- Make review decisions shared across Git clones and durable across index rebuilds.
- Keep read-only queries on the existing SQLite projection.

**Non-goals**

- Store a sequence of prior review events or previous edge states.
- Provide publication IDs, history comparison, or historical body lookup.
- Add a type registry or a general multi-user identity system.

## Data Model

| Object | Current identity or source | Stored data |
|---|---|---|
| Document node | Existing `doc_id` | Current indexed metadata and content revision |
| Code symbol node | Existing `symbol_id` | Current symbol definition and source location |
| Entity node | Existing source-scoped entity identity | Current entity evidence and provenance |
| Directed edge | Stable ID derived from source node, predicate, and target node | Current resolution, review, and effective states |
| Evidence | Stable evidence ID based on producer, origin, source version, and locator | Current evidence content, origin, producer, locator, and any known timestamp |
| Manual decision | Canonical `kb/edge-reviews.json`, keyed by edge ID | Latest review state, actor, timestamp, and optional reason |

`graph_nodes`, `graph_edges`, and `graph_evidence` are derived tables in `kb/index/index.sqlite`. Document and Markdown relations come from `kb/docs`; CodeGraph evidence comes from the indexed code sources; current manual decisions come from the canonical review file. The same semantic edge can retain evidence from Markdown, metadata, CodeGraph, extraction, or entities.

The manual decision map stores the latest decision for each edge. It is not an event log. `actor`, `updated_at`, and `reason` describe that current decision. Old decisions with unknown identity or time remain unknown; indexing does not invent attribution.

## Review File and Migration

- New workspaces use `kb/edge-reviews.json`, which is shared knowledge-base content and is not excluded by the generated ignore rules.
- Reads use the canonical file when it exists. Otherwise, reads may use a valid legacy `.kb-cli/edge-reviews.json` without modifying either path.
- The first index or review write runs under the existing exclusive workspace lock. It atomically writes the valid legacy map to the canonical path before removing the old path. If both paths exist, canonical wins and legacy remains untouched.
- Corrupt canonical data remains authoritative and blocks review writes with `EDGE_REVIEWS_CORRUPT`. Corrupt legacy data is not migrated or overwritten. Read-side indexing can continue with a warning. A write refusal copies the corrupt bytes to `.kb-cli/edge-reviews.corrupt.json` when possible.
- Index projection reads through `read_edge_reviews`; the reader itself does not acquire a workspace lock because indexing and writes already own the exclusive lock. Direct Web fallback reads acquire a shared workspace lock.

## State and Writes

New resolved edges use review state `draft`. Draft edges with valid endpoints remain queryable and traversable. Manual review can confirm or reject an edge; rejection hides it from default graph, `expand`, relationship-constrained search, document details, and the canvas. Explicit include-rejected options expose the current rejected decision and reason.

Document-sourced writes use the source document's `governance.revision` as their expected version. Non-document sources have no document revision to compare. Review changes update the shared decision map under the workspace lock; SQLite is then refreshed from workspace content. Rebuilding the index keeps the same edge IDs and current decision metadata.

## Query Surfaces

- CLI `graph` and Web/MCP graph APIs query edges and bounded paths from the SQLite projection. Edge results can filter by direction, predicate, origin, review/effective state, actor, and known `updated_at` bounds.
- CLI `search --related-to` and the Web search API use relationship conditions to scope candidates. Each matching hit can include its `relationship_paths`; responses also expose degraded-source information.
- `expand` and document details return stored document relations. Rejected rows are hidden by default and can be requested explicitly.
- The graph canvas and evidence panel use the same current projection while retaining CodeGraph display behavior.

There is no publication filter. A `null` graph `updated_at` is unknown and does not match a time bound. Time filters apply to edges; path-mode CLI validation accepts the same timestamp syntax, but path traversal does not filter by time.

## Risks and Trade-offs

- A Git merge conflict in `kb/edge-reviews.json` needs manual resolution. There is no automatic conflict protocol for two clones editing the same edge.
- A corrupt merge is preserved and blocks writes rather than silently discarding decisions.
- Old indexes can be missing the graph projection. They report `GRAPH_PROJECTION_PENDING` for graph queries until `kb-cli index` rebuilds it; document details and `/api/graph` retain their documented pending-window fallbacks.
- Historical review events and prior graph states are deliberately deferred. Rebuild restores the current map and projection, not a history that was never stored.
