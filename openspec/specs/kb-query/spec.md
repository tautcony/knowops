# kb-query Specification

## Purpose

Provides structured metadata browsing, scoped ripgrep full-text search, optimistic revision-checked document fetching, relation graph expansion, and degraded-source reporting.

## Requirements

### Requirement: Metadata Directory Routing via Browse
The system SHALL provide `kb-cli browse` to filter `docs_meta` and `doc_tags` by `category`, `scenario`, `tag_type`, `tags`, `owner`, and `status`, returning matching document summaries and `generation_id`.

#### Scenario: Browsing published documents by category and tag
- **WHEN** the user runs `kb-cli browse --category code --tags auth --status published --json`
- **THEN** the CLI returns matching `docs` with `doc_id`, `title`, `category`, `scenario`, `summary`, `status`, `update_state`, `revision`, `owner`, and `updated_at`

### Requirement: Scoped Ripgrep Search
The system SHALL provide `kb-cli search <query>` that narrows candidates using `index.sqlite` (`category`, `scenario`, `tag_type`, `tags`, `entity`, `related-to`, `status`) and executes targeted `rg` (ripgrep) on candidate `doc.md` files on disk, supporting arbitrary-length Chinese terms, error codes, config keys, and `--regex`.

#### Scenario: Searching two-character Chinese term and error code
- **WHEN** the user runs `kb-cli search "鉴权" --category code --json` or `kb-cli search "KP_AUTH_001" --json`
- **THEN** `rg` matches exact line numbers and section headings on disk and returns ranked `hits` with `revision`, `content_hash`, `start_line`, `end_line`, `matched_lines`, and `snippet`

### Requirement: Optimistic Revision-Checked Fetch and Relation Expand
The system SHALL provide `kb-cli fetch <doc_id> [--section <anchor> | --lines A-B] [--revision <N>] [--with-meta]` holding `LOCK_SH` during version check and file read, and `kb-cli expand <doc_id> [--depth 1] [--direction both|out|in] [--include-entity-candidates]`.

#### Scenario: Concurrent update causes revision mismatch on fetch
- **WHEN** `kb-cli fetch <doc_id> --lines 10-20 --revision 2 --json` is called after the document has updated to `revision: 3`
- **THEN** the CLI returns error code `REVISION_MISMATCH` along with `current_revision: 3`

### Requirement: Unified Needs-Review Visibility and Degraded Source Disclosure
The system SHALL apply `search.include_needs_review` from `kb-cli.yaml` (default `true`, overridable via `--include-needs-review` / `--exclude-needs-review`) consistently across `browse`, `search`, `fetch`, `expand`, and `codegraph`, and populate `degraded_sources` in every read-only `--json` response.

#### Scenario: Zero hits with failed source reports degraded_sources
- **WHEN** `kb-cli search "nonexistent" --json` returns zero hits while a source in scope has `failed_count > 0`
- **THEN** `data.hits` is empty and `degraded_sources` lists the affected `source_id`, `failed_count`, `unsupported_count`, and `last_error`

### Requirement: Multi-Mode Tag Filtering, Exclusion, Presets, and Symbol Matching
The system SHALL extend `kb-cli browse` and `kb-cli search` to accept `--tag-mode <all|any>` (defaulting to `search.default_tag_mode` in `kb-cli.yaml`, which defaults to `all`), `--exclude-tags <t1,t2>`, `--preset <name>` (expanding presets from `kb-cli.yaml` `search.presets` or `taxonomy.yaml` `tag_presets`), and `--include-symbols` (returning matching code symbols from `symbol_tags` in a top-level `symbols` array). All tag inputs SHALL be alias-normalized and deduplicated prior to SQLite filtering, and `--preset` filters SHALL always intersect with explicit `--tags`.

#### Scenario: Intersectional tag filtering with duplicate alias deduplication
- **WHEN** a user runs `kb-cli search "timeout" --preset ops --tags 运维,ops:config --tag-mode all --json`
- **THEN** the system resolves `preset=ops` and `运维` both to `role:ops`, deduplicates the required tag set to `{role:ops, ops:config}`, intersects candidates having both tags in `doc_tags`, and runs targeted `rg` only on those candidates

#### Scenario: Excluding tags and including symbol-level matches
- **WHEN** a user runs `kb-cli browse --tags role:ops --exclude-tags stage:deprecated --include-symbols --json`
- **THEN** the system excludes documents carrying `stage:deprecated`, includes `tags` and `tag_type` on returned `docs` items, and returns matching code symbols from `symbol_tags` in `symbols`
