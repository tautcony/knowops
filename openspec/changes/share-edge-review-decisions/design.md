# Design

## Context

See [proposal.md](./proposal.md) for motivation. `knowledge_graph.py` currently owns read/validation/write logic for `.kb-cli/edge-reviews.json`. Production index and review-write entry points already hold the exclusive workspace lock; CLI graph reads and `/api/search` hold a shared lock, while Web document-detail and `/api/graph` pending-projection fallbacks must lock their direct review-file reads. Index projections consume decisions inside an SQLite transaction. The generated ignore rules exclude derived `kb/index/` and local `.kb-cli/` data, but do not exclude `kb/edge-reviews.json`. The Web actor already uses `workspace_shared_principal` in token mode.

## Goals / Non-Goals

**Goals:**

- Make the canonical file tracked knowledge-base content and ensure index/query/write paths agree on which file is authoritative.
- Preserve decisions and corruption protection through migration, partial failures, rebuilds, and Git clone/pull.
- Keep migration writes inside existing exclusive-lock owners, without nested `fcntl` locks or read-side writes.

**Non-Goals:**

- Add a decision history or merge/conflict protocol for two clones editing the same edge concurrently.
- Change the review API request shape, stable edge IDs, or single-user/token authorization model.
- Modify ignore rules unless a concrete generated-rule test shows the canonical file is ignored.

## Decisions

- **Canonical-first selection stays in `knowledge_graph.py`.** Add a canonical path helper for `kb/edge-reviews.json` and a legacy helper for `.kb-cli/edge-reviews.json`. `read_edge_reviews` selects canonical whenever it exists; only when absent does it read the legacy path. A valid legacy read returns decisions without writing either path. When both are present, canonical data wins and the legacy file is left untouched. Web document-detail and graph fallback code that reads the file directly will hold the shared workspace lock around that read; the reader itself will not lock because index and write callers already own the exclusive lock.
- **Migration is an explicit write preparation step.** A migration helper validates with the same parser, writes the canonical JSON through a temporary sibling plus `os.replace`, and removes the legacy file only after canonical replacement succeeds. If a crash happens between those steps, the next read selects canonical and does not overwrite either file. `run_index` invokes this helper before opening the indexing transaction; `save_edge_review` and `clear_edge_review` invoke it through their write path. These calls rely on their existing exclusive workspace lock owner and do not acquire another lock.
- **Corruption remains source-specific and fail-closed for review writes.** A corrupt canonical file is authoritative: read paths report the existing warning, and write paths raise `EDGE_REVIEWS_CORRUPT` without consulting a valid legacy file. If canonical is absent and legacy is corrupt, index reads report a warning and leave it untouched; a review write refuses to migrate or overwrite it and retains the existing `.kb-cli/edge-reviews.corrupt.json` backup behavior. A valid canonical file is used when an unrelated legacy file also exists.
- **Projection remains derived from the canonical decision map.** Index projection reads the selected file through `read_edge_reviews`; rebuild continues to apply the same stable edge IDs and project current state, actor, timestamp, and reason. No SQLite connection remains open during filesystem migration.
- **Git is the sharing mechanism.** Do not introduce a new ignore exception or change `DEFAULT_GITIGNORE_ENTRIES` unless a fresh `init` fixture proves `git check-ignore` excludes the canonical path. A/B Git clones verify the user-visible round trip using isolated temporary repositories; the agent's working repository is not staged or committed.
- **Actor identity is unchanged and explicit.** Local loopback review actions retain the OS account actor. Token-authenticated review actions retain `actor_kind=web_credential` and `identity_source=workspace_shared_principal`; token mode does not identify individual users.

## Risks / Trade-offs

- [Two clones edit the same decision before either pulls] → The last Git merge/write may conflict; automatic conflict resolution is out of scope, and a corrupt/invalid merge must block review writes rather than discard decisions.
- [The process stops after canonical replacement but before deleting a valid legacy file] → Canonical-first reads make this safe; the leftover legacy file is not allowed to replace canonical data.
- [A generated ignore template changes later] → The regression checks a fresh `init` workspace with `git check-ignore` and catches an accidental exclusion.

## Migration Plan

1. Reads use canonical when present, otherwise valid legacy, without modifying either path.
2. On the first index or review write under the existing exclusive lock, atomically materialize the valid legacy map at the canonical path; after the canonical replace succeeds, remove the legacy file.
3. Index and review writes continue against canonical. If both existed before the operation, canonical wins and legacy remains untouched.
4. If canonical is corrupt, block review writes and preserve the corrupt canonical file with its backup under `.kb-cli/`. If only legacy is corrupt, preserve it, keep the existing warning/error behavior, and do not create canonical data from it.
5. To downgrade after migration, copy the canonical file back to the legacy path before running the older release. Do not delete the canonical file as a rollback step because the migrated legacy path may already have been removed; normal source control retains the canonical decision file.

## Open Questions

None.
