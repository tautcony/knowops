# tagging-system Specification

## Purpose
Provides a multi-dimensional namespaced tagging taxonomy, alias normalization, rule/AST/LLM tag generation, curated override and exclusion governance, tag facet aggregation, and perspective-based retrieval presets across documents and code symbols.

## Requirements

### Requirement: Controlled Namespaced Tag Taxonomy and Alias Normalization
The system SHALL define controlled namespaces (`role`, `stage`, `ops`, `req`), semi-controlled/open namespaces (`domain`, `tech`, `topic`), `tag_aliases`, `tag_presets` (`req`, `dev`, `test`, `ops`), and per-scenario `default_tags` in `rules/taxonomy.yaml` without redundant `default_tag_type` or `tag_type` fields and without silent deep-merge or legacy key-pop shims on config load. Rich parsers SHALL emit only valid namespaced tags (never unprefixed format tags such as `docx`, `excel`, or `pdf`), and tag normalization SHALL resolve aliases case-insensitively and coerce explicit user unprefixed non-alias tags to `topic:<normalized_value>`.

#### Scenario: Alias resolution and open-namespace coercion
- **WHEN** a user or pipeline provides `运维` or `Clock Skew`
- **THEN** the system normalizes `运维` to `role:ops` (namespace `role`) and coerces `Clock Skew` to `topic:clock_skew` (namespace `topic`)

#### Scenario: Scenario default tags and tag_type assignment
- **WHEN** a document under `release/deploy_log` or `product_doc/requirement_spec` is processed by `kb-cli meta`
- **THEN** the document receives the scenario's configured `default_tags` from `taxonomy.yaml` without leaking raw format tags (`docx`/`excel`/`pdf`) into `topic:*` and without writing `tag_type`

### Requirement: Multi-Source Tag Generation with Curated Protection
The system SHALL generate tags from three sources—deterministic metadata/content rules (`origin=rule`), AST CodeGraph symbol analysis (`origin=ast`), and LLM knowledge extraction (`origin=llm`)—and SHALL merge them with human-curated tags (`curated.extra_tags`, `origin=curated`) while filtering out any tag listed in `curated.excluded_tags` and validating all tags against secret redaction rules.

#### Scenario: Excluded tag prevents automatic re-addition
- **WHEN** a human adds `ops:deploy` to `curated.excluded_tags` in `doc.meta.json` and `kb-cli meta` or LLM extraction re-runs
- **THEN** `ops:deploy` is excluded from the indexed effective tags for that document

#### Scenario: AST symbol-level tag derivation
- **WHEN** CodeGraph extracts a symbol with a `uses_config` edge, `reads_table`/`writes_table` edge, or language parser route/CLI hint
- **THEN** the system assigns derived tags (such as `role:ops` + `ops:config`, `req:data_model`, or `req:interface_contract`) to that symbol in `symbol_tags` and aggregates them to the owning code document

### Requirement: Tag Facets and CLI Tag Management
The system SHALL separate pure tag algebra (`core/tags.py`), facet querying (`core/search/query.py` via `kb-cli tags facets`), and batch retagging (`core/pipeline/retag.py` via `kb-cli tags retag [--doc <id>] [--force]`), where retagging re-evaluates deterministic rule tags directly on `kb/docs/` without `tag_type`, respects human body divergence unless `--force`, increments `revision` on change, and refreshes `index.sqlite`.

#### Scenario: Viewing tag facets
- **WHEN** the user runs `kb-cli tags facets --json`
- **THEN** the system returns namespace-grouped tag counts for documents and code symbols along with `generation_id`

#### Scenario: Retagging existing documents without staging
- **WHEN** the user runs `kb-cli tags retag --json` on a workspace with no files in `kb/sources/staging/`
- **THEN** eligible documents in `kb/docs/` have their deterministic `tags` re-evaluated, `curated` and structured `llm_tags` preserved, and `index.sqlite` updated
