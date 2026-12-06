# Tasks

## 1. Canonical decision store

- [x] 1.1 Add canonical and legacy path selection in `knowledge_graph.py`; verify canonical precedence, read-only legacy fallback, and no filesystem mutation in focused tests. Protect direct pending-projection review-file reads in Web document details and `/api/graph` with shared workspace locks.
- [x] 1.2 Preserve fail-closed validation for both paths; verify corrupt canonical blocks writes and corrupt legacy is neither migrated nor overwritten, with backups at `.kb-cli/edge-reviews.corrupt.json`.

## 2. Atomic migration and index lifecycle

- [x] 2.1 Migrate a valid legacy map atomically on first index or review write under the existing exclusive lock; verify a fresh legacy fixture migrates once, subsequent writes use canonical, and rebuild preserves all decisions.
- [x] 2.2 Verify migration does not acquire a nested workspace lock, and that `kb-cli init` does not ignore `kb/edge-reviews.json` using `git check-ignore` in a fresh fixture.

## 3. Shared clone behavior and documentation

- [x] 3.1 Add a temporary local Git origin with clones A and B; verify A's committed rejection, actor, timestamp, and reason appear in B after pull and index, and repeat after `index --rebuild`.
- [x] 3.2 Update README, `doc/02`, `doc/04`, and `AGENTS.md` §4.3 to describe the canonical shared file, legacy migration, corruption behavior, rebuild persistence, and shared-principal identity in token mode.
- [x] 3.3 Run P1-P2-6 regressions and `uv run pytest -q`; verify no generated workspace data is added to Git and `git diff --check` passes.
