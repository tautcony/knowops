# tagging-system Specification

## Purpose
Provides a multi-dimensional namespaced tagging taxonomy, alias normalization, rule/AST/LLM tag generation, curated override and exclusion governance, tag facet aggregation, and perspective-based retrieval presets across documents and code symbols.

## Requirements

### Requirement: Controlled Namespaced Tag Taxonomy and Alias Normalization
The system SHALL define controlled namespaces (`role`, `stage`, `ops`, `req`), semi-controlled/open namespaces (`domain`, `tech`, `topic`), `tag_aliases` (e.g., `运维` -> `role:ops`, `需求` -> `role:req`), `tag_presets` (`req`, `dev`, `test`, `ops`, i.e. 需求分析/编码/测试/运维, exposed in that canonical order by `tags list` and every consumer), and per-scenario `default_tags` and `default_tag_type` in `rules/taxonomy.yaml`. `load_taxonomy` SHALL deep-merge missing tag taxonomy defaults from the bundled contract for existing workspaces, and tag normalization SHALL resolve aliases case-insensitively and coerce valid unprefixed non-alias tags to `topic:<normalized_value>`.

#### Scenario: Alias resolution and open-namespace coercion
- **WHEN** a user or pipeline provides `运维` or `Clock Skew`
- **THEN** the system normalizes `运维` to `role:ops` (namespace `role`) and coerces `Clock Skew` to `topic:clock_skew` (namespace `topic`)

#### Scenario: Scenario default tags and tag_type assignment
- **WHEN** a document under `release/deploy_log` or `product_doc/requirement_spec` is processed by `kb-cli meta` without an existing `tag_type`
- **THEN** the document receives the scenario's configured `default_tags` and `default_tag_type` from `taxonomy.yaml`

### Requirement: Multi-Source Tag Generation with Curated Protection
The system SHALL generate tags from three sources—deterministic metadata/content rules (`origin=rule`), AST CodeGraph symbol analysis (`origin=ast`), and LLM knowledge extraction (`origin=llm`)—and SHALL merge them with human-curated tags (`curated.extra_tags`, `origin=curated`) while filtering out any tag listed in `curated.excluded_tags` and validating all tags against secret redaction rules.

#### Scenario: Excluded tag prevents automatic re-addition
- **WHEN** a human adds `ops:deploy` to `curated.excluded_tags` in `doc.meta.json` and `kb-cli meta` or LLM extraction re-runs
- **THEN** `ops:deploy` is excluded from the indexed effective tags for that document

#### Scenario: AST symbol-level tag derivation
- **WHEN** CodeGraph extracts a symbol with a `uses_config` edge, `reads_table`/`writes_table` edge, or language parser route/CLI hint
- **THEN** the system assigns derived tags (such as `role:ops` + `ops:config`, `req:data_model`, or `req:interface_contract`) to that symbol in `symbol_tags` and aggregates them to the owning code document

### Requirement: Tag Facets and CLI Tag Management
The system SHALL provide `kb-cli tags list` (listing configured namespaces, controlled tags, presets, and aliases), `kb-cli tags facets` (reporting document and symbol counts per tag grouped by namespace), and `kb-cli tags retag [--doc <id>] [--force]` (re-evaluating deterministic rule tags directly on `kb/docs/` without requiring `staging/`, respecting `lock_human_edits` unless `--force`, incrementing `revision` on change, and refreshing `index.sqlite`).

#### Scenario: Viewing tag facets
- **WHEN** the user runs `kb-cli tags facets --json`
- **THEN** the system returns namespace-grouped tag counts for documents and code symbols along with `generation_id`

#### Scenario: Retagging existing documents without staging
- **WHEN** the user runs `kb-cli tags retag --json` on a workspace with no files in `kb/sources/staging/`
- **THEN** unlocked documents in `kb/docs/` have their `tags` and `tag_type` re-evaluated, `curated` and `llm_tags` preserved, and `index.sqlite` updated
