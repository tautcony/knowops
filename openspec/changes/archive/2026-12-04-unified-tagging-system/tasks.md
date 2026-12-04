# Tasks

## 1. Taxonomy, Metadata, and SQLite Schema Contracts

- [x] 1.1 Extend `rules/taxonomy.yaml` and `kb_cli/resources/contracts/taxonomy.yaml` with `tag_taxonomy` (`role`, `stage`, `ops`, `req`, `domain`, `tech`, `topic`), `tag_aliases`, `tag_presets` (`req`, `dev`, `test`, `ops` — 需求分析/编码/测试/运维, emitted in that canonical order by `list_tag_catalog`), and per-scenario `default_tags` / `default_tag_type`; update `kb_cli/core/config.py:load_taxonomy` to deep-merge missing tag taxonomy sections from bundled defaults for existing workspaces and update `kb_cli/web/config_center.py` validation; verify via `load_taxonomy` and config validation pytest cases.
- [x] 1.2 Extend `rules/meta.schema.json` and `kb_cli/resources/contracts/meta.schema.json` to allow `llm_tags`, `llm_tag_details`, and `curated.excluded_tags` while keeping existing v1.1 `doc.meta.json` valid, and update `kb_cli/core/pipeline/validate.py` to check tags for redaction leaks; verify with schema and `kb-cli validate` tests.
- [x] 1.3 Extend `rules/index_schema.sql` and `kb_cli/resources/contracts/index_schema.sql` with `doc_tags` columns (`namespace`, `origin`, `confidence`) and `symbol_tags`, update `kb_cli/core/db.py` (`open_index_db` schema check + `migrate_index_db_in_tx` running `ALTER TABLE` before creating new-column indexes); verify migration on both fresh and existing v1.1 `index.sqlite` via pytest.

## 2. Tag Normalization & Deterministic Rule Tagging (`kb-cli meta`)

- [x] 2.1 Implement `kb_cli/core/tags.py` supporting `<namespace>:<value>` parsing, `tag_aliases` resolution, `topic:` coercion for unprefixed non-alias tags, `tag_presets` expansion, and deterministic content/entity rule matching; verify unit tests pass for alias resolution, coercion, and rule matching.
- [x] 2.2 Update `kb_cli/core/pipeline/meta.py` to populate `tag_type` (from scenario `default_tag_type` if unset) and rule-derived `tags` while preserving `llm_tags`, `llm_tag_details`, `curated.extra_tags`, and `curated.excluded_tags`; update `kb_cli/core/pipeline/merge_review.py` to preserve `llm_tags` and `llm_tag_details` on `.proposed` merges; verify via `kb-cli meta` and merge-review tests.

## 3. Indexing, Facets, and Multi-Mode Retrieval

- [x] 3.1 Update `kb_cli/core/search/index.py` to compute effective tags `(tags ∪ ast_tags ∪ llm_tags ∪ curated.extra_tags) - curated.excluded_tags` with `origin` precedence (`curated > llm > ast > rule`), `namespace`, and `confidence`, ensuring `symbol_tags` are updated/cleaned before `doc_tags` in both incremental and rebuild modes; verify via `kb-cli index --rebuild` and incremental index tests.
- [x] 3.2 Update `kb_cli/core/search/query.py` and `kb_cli/cli.py` to support `--tag-mode (all|any)` (default from `search.default_tag_mode`, defaulting to `all`), `--exclude-tags`, `--preset`, alias normalization + deduplication before `HAVING COUNT(DISTINCT ...)`, `tags`/`tag_type` in `browse_docs` output, and `--include-symbols` returning `symbols`; verify intersection (`all`), union (`any`), exclusion, duplicate-alias, and preset queries with pytest.
- [x] 3.3 Implement `kb-cli tags list`, `kb-cli tags facets`, and `kb-cli tags retag [--doc <id>] [--force]` (operating directly on `kb/docs/` without requiring `staging/`, respecting `lock_human_edits` unless `--force`) in `kb_cli/cli.py` and `kb_cli/core/tags.py`; verify CLI JSON output, facet counts, and retag behavior via pytest.

## 4. AST Symbol-Level Tagging (`codegraph`)

- [x] 4.1 Extend `CodeSymbol` (`kb_cli/parsers/models.py`) and code parsers (`kb_cli/parsers/code/*.py`) with optional route/CLI hints where applicable, and derive `symbol_tags` in `kb_cli/core/search/index.py` from `code_symbols.kind`, `code_edges.edge_type` (`uses_config` -> `role:ops, ops:config`, `reads_table`/`writes_table` -> `req:data_model`), and parser hints within the repo-scoped transaction, aggregating them to code document tags; verify with CodeGraph tagging tests.

## 5. LLM Extraction Tagging (`extract-project-knowledge`)

- [x] 5.1 Update `skills/extraction/extract-project-knowledge/SKILL.md` (and `kb_cli/resources/skills/extraction/extract-project-knowledge/SKILL.md`) to instruct extracting `suggested_tags` and optional per-item `tags`, and update `kb_cli/core/extraction/queue.py` (`_create_job_snapshot`) to inject workspace `tag_taxonomy` into the job snapshot.
- [x] 5.2 Update `kb_cli/core/extraction/validator.py` (with optional `taxonomy` parameter), `kb_cli/resources/skills/extraction/verify-source-evidence/scripts/verify_candidate.py`, `kb_cli/core/extraction/worker.py` (`apply_validated_candidate`), and `kb_cli/web/docs_api.py` (`POST /api/docs/{doc_id}/merge` for `job_id`) to validate/normalize `suggested_tags`, persist `llm_tags` + `llm_tag_details` respecting `curated.excluded_tags`, and refresh `index.sqlite`; verify with extraction validator, worker, and Web merge pytest cases.

## 6. Web Management UI & Agent Skills Integration

- [x] 6.1 Add `GET /api/tags/facets` (with filter parameters and `index_ready: false` handling), extend `GET /api/catalog` and `GET /api/search` (sharing filter/preset/symbol logic and forwarding `owner`), and extend `GET/PUT /api/docs/{doc_id}` (returning origin-annotated tags and persisting `extra_tags`/`excluded_tags`/`llm_tags` with alias normalization and secret checks) in `kb_cli/web/docs_api.py`; verify with Web API pytest suite.
- [x] 6.2 Update `web/src/views/CatalogView.vue` with a perspective preset switcher (`全部 / 需求分析视角 / 编码视角 / 测试视角 / 运维视角`, driven by `presets[]` from `/api/catalog`), namespaced tag facet filters, and `runSearch` parameter forwarding, and update `web/src/views/DocDetailView.vue` with a multi-origin tag viewer/editor and `409` conflict banner handling on `saveMeta`; verify frontend TypeScript build (`npm run build`).
- [x] 6.3 Update `kb_cli/resources/skills/agent/kb-{browse,search,analyze}/SKILL.md` (and `skills/agent/kb-{browse,search,analyze}/SKILL.md`) for perspective-driven `--preset` / `--tags` / `--tag-mode` usage, and update `kb_cli/core/skills_release.py` (`AGENTS.md` allowlist) and `tests/test_skills_validation.py` (`VALID_CLI_COMMANDS` for `tags list`/`tags facets`); verify `tests/test_skills_validation.py` passes.

## 7. End-to-End Verification

- [x] 7.1 Run the full pytest test suite (`pytest`) and frontend build (`cd web && npm run build`) and confirm all tests and builds pass cleanly.
