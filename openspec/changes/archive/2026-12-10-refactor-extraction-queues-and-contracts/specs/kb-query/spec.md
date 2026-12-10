# Spec Delta

## MODIFIED Requirements

### Requirement: Metadata Directory Routing via Browse
The system SHALL provide `kb-cli browse` using the shared `query_docs_meta` filter over `docs_meta` and `doc_tags` by `category`, `scenario`, `tags`, `owner`, and `status` (without `tag_type` or `include_needs_review` filtering), returning matching non-`deprecated` document summaries (without `tag_type`) and `generation_id` even when `graph_projection_state` is pending.

#### Scenario: Browsing published documents by category and tag
- **WHEN** the user runs `kb-cli browse --category code --tags auth --status published --json`
- **THEN** the CLI returns matching `docs` with `doc_id`, `title`, `category`, `scenario`, `summary`, `status`, `update_state`, `revision`, `owner`, and `updated_at` (without `tag_type`)

#### Scenario: Browse remains available when graph projection is pending
- **WHEN** `graph_projection_state` is pending and the user runs `kb-cli browse --category code --json`
- **THEN** `browse` succeeds and returns matching documents without raising `GRAPH_PROJECTION_PENDING`

### Requirement: Scoped Ripgrep Search
The system SHALL provide `kb-cli search <query>` that narrows candidates using the shared `query_docs_meta` filter (`category`, `scenario`, `tags`, `entity`, `related-to`, `status`, without `tag_type` or `include_needs_review`), resolves `--related-to` exclusively from `graph_edges` (`effective_state="active"` with non-`deprecated` document endpoints), trusts indexed `docs_meta.llm_processing_state`, and executes targeted `rg` (ripgrep) on candidate `doc.md` and current `extraction.md` files on disk.

#### Scenario: Searching two-character Chinese term and error code
- **WHEN** the user runs `kb-cli search "鉴权" --category code --json` or `kb-cli search "KP_AUTH_001" --json`
- **THEN** `rg` matches exact line numbers and section headings on disk and returns ranked `hits` with `revision`, `content_hash`, `start_line`, `end_line`, `matched_lines`, and `snippet`

#### Scenario: Related search excludes deprecated endpoints and rejected edges
- **WHEN** document A links to deprecated document B and has a deleted edge to document C, and the user runs `kb-cli search "auth" --related-to A --json`
- **THEN** neither B nor C is included in search candidates or `relationship_paths`

### Requirement: Unified Needs-Review Visibility and Degraded Source Disclosure
The system SHALL expose all non-`deprecated` documents directly across `browse`, `search`, `fetch`, `expand`, and `codegraph` without `include_needs_review` query interception branches or `search.include_needs_review` config gating (retaining `governance.status` and `update_state` solely as secondary metadata), and SHALL populate `degraded_sources` in every read-only `--json` response.

#### Scenario: Zero hits with failed source reports degraded_sources
- **WHEN** `kb-cli search "nonexistent" --json` returns zero hits while a source in scope has `failed_count > 0`
- **THEN** `data.hits` is empty and `degraded_sources` lists the affected `source_id`, `failed_count`, `unsupported_count`, and `last_error`

#### Scenario: Non-deprecated document with needs_review state is returned by default
- **WHEN** a non-`deprecated` document has `update_state: "needs_review"` and a user runs `kb-cli browse --json` or `kb-cli search <query> --json`
- **THEN** the document is included in results without requiring an `--include-needs-review` flag

### Requirement: Multi-Mode Tag Filtering, Exclusion, Presets, and Symbol Matching
The system SHALL extend `kb-cli browse` and `kb-cli search` to accept `--tag-mode <all|any>` (defaulting to `search.default_tag_mode` in `kb-cli.yaml`, which defaults to `all`), `--exclude-tags <t1,t2>`, `--preset <name>` (expanding presets from `kb-cli.yaml` `search.presets` or `taxonomy.yaml` `tag_presets`), and `--include-symbols` (returning matching code symbols from `symbol_tags` in a top-level `symbols` array). All tag inputs SHALL be alias-normalized and deduplicated prior to SQLite filtering, and `--preset` filters SHALL always intersect with explicit `--tags`.

#### Scenario: Intersectional tag filtering with duplicate alias deduplication
- **WHEN** a user runs `kb-cli search "timeout" --preset ops --tags 运维,ops:config --tag-mode all --json`
- **THEN** the system resolves `preset=ops` and `运维` both to `role:ops`, deduplicates the required tag set to `{role:ops, ops:config}`, intersects candidates having both tags in `doc_tags`, and runs targeted `rg` only on those candidates

#### Scenario: Excluding tags and including symbol-level matches
- **WHEN** a user runs `kb-cli browse --tags role:ops --exclude-tags stage:deprecated --include-symbols --json`
- **THEN** the system excludes documents carrying `stage:deprecated`, includes `tags` (without `tag_type`) on returned `docs` items, and returns matching code symbols from `symbol_tags` in `symbols`
