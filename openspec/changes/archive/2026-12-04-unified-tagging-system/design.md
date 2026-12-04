# Design

## Context

`kb-cli` currently has `tag_type`, `tags`, and `curated.extra_tags` in `doc.meta.json` and `doc_tags` in `index.sqlite`, but lacks a controlled tag taxonomy, rule/AST/LLM tag producers, multi-mode tag query semantics, and UI tag governance (see `proposal.md` for motivation).

## Goals / Non-Goals

**Goals:**
- Unify document parsing (`meta.py`), AST symbol extraction (`codegraph`), and LLM knowledge extraction (`extraction`) around a single namespaced tag model (`namespace:value`).
- Support perspective-driven retrieval across the delivery chain — `role:req` (需求分析), `role:dev` (编码), `role:test` (测试), `role:ops` (运维) — with `AND`/`OR`/`NOT` filtering, alias normalization, and workspace presets.
- Preserve human authority: human additions (`curated.extra_tags`) and human rejections (`curated.excluded_tags`) must never be overwritten by automated `meta`, `retag`, or `extraction` runs.
- Keep `doc.meta.json` backward-compatible with existing v1.1 documents (missing `llm_tags` or `curated.excluded_tags` default to `[]`).

**Non-Goals:**
- Embedding/vector semantic tagging or external taxonomy servers (all tag resolution stays local, deterministic, and inspectable in YAML/JSON/SQLite).
- Full-text indexing of `doc.md` into SQLite (retrieval continues to use `index.sqlite` narrowing + targeted `rg`).

## Decisions

### 1. Controlled vs Open Namespaces, Aliases & Presets (`rules/taxonomy.yaml`)
- **Format**: Tags use lowercase `<namespace>:<value>` (`^[a-z][a-z0-9_]*:[a-z0-9][a-z0-9_-]*$`).
- **Governance Tiers**:
  - *Closed/Controlled* (`role`, `stage`, `ops`, `req`): enumerated in `tag_taxonomy.<ns>.values` with `label` and `description`.
  - *Semi-Controlled* (`domain`, `tech`): seeded in `tag_taxonomy`, extensible by deterministic rules/AST/LLM.
  - *Open* (`topic`): arbitrary normalized values. Unprefixed tags that do not match `tag_aliases` are coerced to `topic:<slug>` (spaces/hyphens normalized to `_`).
- **Scenario Defaults**: Each scenario under `categories.<cat>.scenarios.<scn>` may define `default_tags: [...]` and `default_tag_type: "..."`.
- **Presets**: `tag_presets` in `taxonomy.yaml` defines four role-aligned perspectives in the canonical delivery order `req` → `dev` → `test` → `ops` (需求分析/编码/测试/运维), each as `{label, tags: ["role:<x>"], exclude_tags: ["stage:deprecated"]}`, overridable via `kb-cli.yaml` `search.presets`. `list_tag_catalog` emits `presets[]` in that canonical order (custom presets appended after) so CLI, Web switcher and skills agree.
- **Workspace Backward Compatibility (`config.py:load_taxonomy`)**: Because `init_workspace` does not overwrite `<ws>/rules/taxonomy.yaml`, `load_taxonomy(root)` will deep-merge `tag_taxonomy`, `tag_aliases`, `tag_presets`, and per-scenario `default_tags`/`default_tag_type` from the bundled `contracts/taxonomy.yaml` when missing in `<ws>/rules/taxonomy.yaml`. `config_center.py` (`validate_config_draft`) will validate these optional sections.

### 2. Metadata Schema & `confidence` Persistence (`rules/meta.schema.json`)
- **Decision**: Keep `tags: list[str]` (rule + AST tags) and `curated.extra_tags: list[str]`; add `llm_tags: list[str]` (with `default: []`), `llm_tag_details: list[{tag, confidence, reason?}]` (optional, `default: []` so `confidence` survives `kb-cli index --rebuild` from `kb/docs/` alone), and `curated.excluded_tags: list[str]` (matching `tags` item constraints: `minLength: 1, maxLength: 64, uniqueItems: true`).
- **Effective Tag Merge**: `effective = (tags ∪ ast_tags ∪ llm_tags ∪ curated.extra_tags) - curated.excluded_tags`, with `origin` precedence `curated > llm > ast > rule`.
- **Preservation**: Both `apply_validated_candidate` (`worker.py`) and `POST /api/docs/{doc_id}/merge` (`docs_api.py`) will share a helper to persist `llm_tags` + `llm_tag_details`; `merge_review.py` will preserve `llm_tags` and `llm_tag_details` alongside `curated` during `.proposed` merges. `validate.py` will run `detect_unredacted_secrets` on all tag arrays.

### 3. SQLite Schema, Migration Ordering & `run_index` Sequencing
- **Schema (`rules/index_schema.sql`)**:
  - `doc_tags`: add `namespace TEXT NOT NULL DEFAULT 'topic'`, `origin TEXT NOT NULL DEFAULT 'rule'`, `confidence REAL`.
  - `symbol_tags`: `CREATE TABLE IF NOT EXISTS symbol_tags (symbol_id TEXT NOT NULL, tag TEXT NOT NULL, tag_lower TEXT NOT NULL, namespace TEXT NOT NULL DEFAULT 'topic', origin TEXT NOT NULL DEFAULT 'ast', PRIMARY KEY (symbol_id, tag_lower))` plus index `idx_symbol_tags_lower ON symbol_tags(tag_lower)`.
- **Migration Ordering (`db.py`)**:
  - Update `open_index_db` schema-check fast-path to verify `doc_tags.namespace`, `doc_tags.origin`, `doc_tags.confidence`, and `symbol_tags` existence.
  - Execute `ALTER TABLE doc_tags ADD COLUMN ...` in `migrate_index_db_in_tx` **before** creating indexes on `doc_tags(namespace)` or `doc_tags(origin)` (do not place new-column `CREATE INDEX` statements in `index_schema.sql` before `ALTER TABLE` runs).
- **Incremental `run_index` Ordering (`index.py`)**:
  - Extract/refresh `code_symbols`, `code_edges`, and `symbol_tags` (and clean up `symbol_tags` on `rebuild=True`, repo rebuild, and `invalidated_doc_ids`) **before** computing and writing `doc_tags` and `docs_meta.tags_json`, so document-level `ast` tags are aggregated accurately and `origin='ast'` is assigned when a tag matches `symbol_tags` for that `doc_id`.

### 4. AST Symbol Tagging (`kb_cli/parsers/code/*`, `index.py`)
- **Decision**: Derive `symbol_tags` deterministically in `index.py` from `code_symbols.kind`, `code_edges.edge_type` (`uses_config` -> `role:ops, ops:config`; `reads_table`/`writes_table` -> `req:data_model`), and optional `hints`/`annotations` emitted on `CodeSymbol` (`parsers/models.py`) by code parsers (e.g., `@RestController`/`@RequestMapping`/Flask/FastAPI routes -> `req:interface_contract`; Shell `kubectl`/`systemctl`/`helm`/`sqlplus` -> `role:ops, ops:deploy`).

### 5. Query Semantics, `--include-symbols`, and `kb-cli tags` (`query.py`, `cli.py`)
- **Preset & Mode**: `search.default_tag_mode` in `kb-cli.yaml` defaults to `"all"`. `--preset` tags are always intersected with explicit `--tags`; `--tags` uses `--tag-mode` (`all` or `any`). All tags are alias-normalized and deduplicated **before** building `HAVING COUNT(DISTINCT dt.tag_lower) = ?`.
- **`--include-symbols` Output**: `browse` and `search` (and `/api/catalog`, `/api/search`) return a top-level `symbols: [{symbol_id, doc_id, repo_id, file_path, lang, kind, qualified_name, start_line, end_line, tags}]` array matched via `symbol_tags` when `--include-symbols` is set. `browse_docs` also includes `tags` and `tag_type` in `docs[]`.
- **`kb-cli tags retag`**: Operates directly on `kb/docs/` (no `staging/` required), skips `lock_human_edits: true` unless `--force`, increments `revision` only when `tags`/`tag_type` change, and triggers incremental `run_index`.

### 6. Extraction Snapshot & Skill Validation
- `queue.py` (`_create_job_snapshot`) writes `tag_taxonomy.json` into the job snapshot so isolated extraction agents see controlled tags/aliases.
- `validator.py:validate_candidate(candidate, inputs_map, taxonomy=None)` keeps `taxonomy` optional for backward compatibility with existing tests, validates/normalizes `suggested_tags` and `item.tags`, and `verify_candidate.py` mirrors the same check.
- `skills_release.py` and `tests/test_skills_validation.py` are updated to allow `kb-cli tags list` and `kb-cli tags facets` in read-only Agent skills (and forbid `kb-cli tags retag`).

## Risks / Trade-offs

- **Multi-tag `browse/search --tags a,b` default changing from `OR` to `AND`** → Audited `tests/`: no existing tests assert `OR` semantics. Document `--tag-mode any` in CLI help and agent skills.
- **Noisy LLM `suggested_tags`** → `validator.py` normalizes via `tag_aliases`, enforces `<namespace>:<value>` + secret checks, and records `origin='llm'` so humans can inspect or exclude them in `DocDetailView`.
- **SQLite `ALTER TABLE` on older `index.sqlite`** → `db.py` runs `PRAGMA table_info(doc_tags)` and creates new-column indexes only after columns exist.
