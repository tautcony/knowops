# agent-analysis-skills Specification

## Purpose

Defines read-only Agent skill boundaries and progressive evidence retrieval disciplines for troubleshooting and knowledge base analysis.

## Requirements

### Requirement: Read-Only Agent Skill Boundary
The system SHALL provide six read-only `SKILL.md` files under `skills/agent/` (`kb-browse`, `kb-search`, `kb-codegraph`, `kb-fetch`, `kb-expand`, `kb-analyze`) restricted strictly to read-only `kb-cli` commands (`browse`, `search`, `codegraph`, `fetch`, `expand`, `source status`) and explicitly forbidding access to `sources/archive/` or any write commands.

#### Scenario: Agent skill prohibits write commands and archive access
- **WHEN** any `skills/agent/kb-*/SKILL.md` is inspected
- **THEN** it permits only read-only `kb-cli` commands and explicitly forbids reading `sources/archive/` or invoking `sync/ingest/normalize/meta/index/merge/review/update`

### Requirement: Progressive Evidence Retrieval and Citation Discipline
The system SHALL enforce progressive retrieval (`kb-browse` -> `kb-search`/`kb-codegraph` -> `kb-fetch --revision` -> `kb-expand` -> `kb-analyze`) and require `kb-analyze/SKILL.md` to verify Agent enhancement facts against cited base sources, cite verified lines, mark `needs_review` as `[待审核]`, prioritize `curated.notes`, treat `unresolved` edges/entity candidates as clues, and disclose `degraded_sources`.

#### Scenario: Analyzing a production error with needs_review and revision check
- **WHEN** `kb-analyze` orchestrates troubleshooting for an error code and `kb-fetch` returns `REVISION_MISMATCH` or a `needs_review` document
- **THEN** the skill instructs re-querying latest line numbers on `REVISION_MISMATCH`, tagging `[待审核]` on unreviewed citations, and structuring the output into 结论摘要, 详细分析与证据链, 引用来源清单, and 缺口或待确认项
