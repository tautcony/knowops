# Proposal

## Why

Currently, `kb-cli` has programmatic document parsing, LLM-based knowledge extraction (`fact`/`conflict`/`open_question`), and AST-level CodeGraph symbol splitting, but lacks a cohesive tagging system across these pipelines. When users utilize the knowledge base from a specific working perspective—such as Operations/DevOps (运维) vs. Project Requirements Analysis (项目需求分析)—they cannot accurately filter, slice, and retrieve relevant documents, extracted knowledge, or code symbols by role, domain, or operational/requirement dimensions.

## What Changes

- **Controlled Tag Taxonomy & Aliases**: Extend `rules/taxonomy.yaml` with `tag_taxonomy` (namespaced dimensions: `role:`, `stage:`, `ops:`, `req:`, `domain:`, `tech:`, `topic:`), `tag_aliases` (e.g., `运维` -> `role:ops`, `需求` -> `role:req`), and per-scenario `default_tags`.
- **Metadata & Index Schema Upgrade**: Extend `doc.meta.json` (`rules/meta.schema.json`) with `llm_tags` and `curated.excluded_tags` while preserving `tags` and `curated.extra_tags`; extend `index.sqlite` (`rules/index_schema.sql`) with `namespace`/`origin`/`confidence` on `doc_tags` and a new `symbol_tags` table for AST symbol-level tagging.
- **Three-Source Tag Generation Pipeline**:
  1. *Programmatic Rule Tagging*: `kb-cli meta` assigns scenario `default_tags`, infers `tag_type`, and applies deterministic content/entity rules.
  2. *AST Symbol-Level Tagging*: `codegraph` derives `symbol_tags` from AST edges/annotations/commands (e.g., `uses_config` -> `role:ops`, `ops:config`; API controllers -> `req:interface_contract`) and aggregates them to code documents.
  3. *LLM Extraction Tagging*: Upgrade `extract-project-knowledge` and `extraction` validator/worker to emit `suggested_tags` (and optional per-item `tags`) and safely persist them into `llm_tags` without overwriting human-curated overrides or `excluded_tags`.
- **Perspective & Tag-Driven Retrieval**: Upgrade `kb-cli browse`, `kb-cli search`, `/api/catalog`, and `/api/search` to support `--tag-mode (all|any)`, `--exclude-tags`, `--preset` (e.g. `ops`, `req`), tag alias normalization, and `--include-symbols`; add `kb-cli tags` (`list`, `facets`, `retag`) and `GET /api/tags/facets`.
- **Web UI & Agent Skills Integration**: Add perspective preset switcher and namespaced tag facet filters in `/catalog`, multi-origin tag management in `/docs/:docId`, and perspective-aware tag routing guidance in `kb-browse`/`kb-search`/`kb-analyze` skills.

## Capabilities

### New Capabilities
- `tagging-system`: End-to-end multi-dimensional namespaced tagging taxonomy, alias normalization, rule/AST/LLM tag generation, curated override/exclusion governance, tag facet aggregation, and perspective-based retrieval presets.

### Modified Capabilities
- `kb-index`: Extend `doc_tags` columns (`namespace`, `origin`, `confidence`), add `symbol_tags` table, and index effective merged tags (`rule ∪ ast ∪ llm ∪ curated.extra_tags - curated.excluded_tags`).
- `kb-query`: Extend `browse` and `search` with `--tag-mode`, `--exclude-tags`, `--preset`, tag alias resolution, and symbol-tag retrieval (`--include-symbols`).
- `agent-knowledge-enhancement`: Extend extraction candidate schema and apply flow to produce `suggested_tags` and persist them into `doc.meta.json` (`llm_tags`) while respecting `curated.excluded_tags`.
- `web-management-ui`: Add perspective switcher and tag facet filtering in `/catalog`, tag facet API (`/api/tags/facets`), and multi-origin tag editor in `/docs/:docId`.

## Impact

- **Contracts & Rules**: `rules/taxonomy.yaml`, `rules/meta.schema.json`, `rules/index_schema.sql`, and packaged copies under `kb_cli/resources/contracts/`.
- **Core Python (`kb_cli`)**: `core/config.py`, `core/db.py`, `core/tags.py`, `core/pipeline/{meta,validate,merge_review}.py`, `core/search/{index,query}.py`, `core/extraction/{queue,validator,worker}.py`, `core/skills_release.py`, `parsers/{models,code/*,docs/*,ops/*}`, `cli.py`, `web/{docs_api,config_center}.py`.
- **Skills & Tests**: `skills/extraction/extract-project-knowledge/SKILL.md`, `kb_cli/resources/skills/extraction/verify-source-evidence/scripts/verify_candidate.py`, `kb_cli/resources/skills/agent/kb-{browse,search,analyze}/SKILL.md`, `tests/test_skills_validation.py`.
- **Frontend (`web/src`)**: `views/CatalogView.vue`, `views/DocDetailView.vue`, API client & types.
