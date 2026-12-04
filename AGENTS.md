# Project Agent Instructions

<!-- KB-CLI:START -->
## Knowledge Base Query Instructions (`kb-cli`)

When answering questions about this project's architecture, codebase, specs, operations, or troubleshooting:

- **Use read-only `kb-cli` Agent skills** installed under `.agents/skills/`:
  - `kb-analyze` (orchestrated progressive retrieval & 4-part evidence-backed answers)
  - `kb-browse`, `kb-search`, `kb-codegraph`, `kb-fetch`, `kb-expand`
- **Read-only boundary**: Only invoke read-only `kb-cli` commands (`browse`, `search`, `codegraph`, `fetch`, `expand`, `source status`).
- **Forbidden**: Never read `kb/sources/archive/` or invoke write/governance commands (`init`, `sync`, `ingest`, `normalize`, `meta`, `index`, `merge`, `review`, `update`, `extract`, `pipeline run`).
<!-- KB-CLI:END -->
