# Proposal

## Why

Relationship review and rejection decisions currently live under `.kb-cli/`, which is local state and is not shared with the knowledge base. As a result, another clone can show a relationship as unreviewed or active after the first user reviewed or rejected it. The owner decided that the current decision, actor, timestamp, and reason are shared knowledge-base content; a history of prior decisions is out of scope.

## What Changes

- Store the canonical edge review map at `kb/edge-reviews.json`, beside the knowledge-base content that the decisions govern.
- On the first index or review write under the existing exclusive workspace lock, migrate a valid legacy `.kb-cli/edge-reviews.json` when the canonical file is absent.
- Make the canonical file authoritative when both paths exist. Leave the legacy file untouched in that case.
- Preserve read-only compatibility with a valid legacy file until an index or review write performs migration. Never migrate or overwrite a corrupt legacy file; report its warning. A corrupt canonical file remains authoritative and blocks review writes.
- Preserve existing stable edge IDs, review states, actor, timestamp, reason, and corruption backup behavior across indexing and rebuilds.
- Document that token-authenticated Web actions use the workspace shared principal, not per-user attribution.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `kb-index`: persist shared review decisions with the knowledge base and migrate the legacy file under exclusive locking.
- `kb-query`: read the same shared decisions across clones and retain review state and actor metadata in graph results.

## Impact

Changes affect `kb_cli/core/search/knowledge_graph.py`, the index and review-write entry points, tests, `README.md`, `doc/02`, `doc/04`, and `AGENTS.md` §4.3. The Web request shape does not change. An A/B temporary Git-clone test will verify that a committed decision survives pull and reindex; ordinary repository work will not stage, commit, or push anything.
