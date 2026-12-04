# Spec Delta

## ADDED Requirements

### Requirement: Multi-Mode Tag Filtering, Exclusion, Presets, and Symbol Matching
The system SHALL extend `kb-cli browse` and `kb-cli search` to accept `--tag-mode <all|any>` (defaulting to `search.default_tag_mode` in `kb-cli.yaml`, which defaults to `all`), `--exclude-tags <t1,t2>`, `--preset <name>` (expanding presets from `kb-cli.yaml` `search.presets` or `taxonomy.yaml` `tag_presets`), and `--include-symbols` (returning matching code symbols from `symbol_tags` in a top-level `symbols` array). All tag inputs SHALL be alias-normalized and deduplicated prior to SQLite filtering, and `--preset` filters SHALL always intersect with explicit `--tags`.

#### Scenario: Intersectional tag filtering with duplicate alias deduplication
- **WHEN** a user runs `kb-cli search "timeout" --preset ops --tags 运维,ops:config --tag-mode all --json`
- **THEN** the system resolves `preset=ops` and `运维` both to `role:ops`, deduplicates the required tag set to `{role:ops, ops:config}`, intersects candidates having both tags in `doc_tags`, and runs targeted `rg` only on those candidates

#### Scenario: Excluding tags and including symbol-level matches
- **WHEN** a user runs `kb-cli browse --tags role:ops --exclude-tags stage:deprecated --include-symbols --json`
- **THEN** the system excludes documents carrying `stage:deprecated`, includes `tags` and `tag_type` on returned `docs` items, and returns matching code symbols from `symbol_tags` in `symbols`
