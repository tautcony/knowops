## ADDED Requirements

### Requirement: OpenAI-Compatible LLM Enhancement
The system SHALL support `--with-llm` on `kb-cli normalize`, `kb-cli meta`, and `kb-cli pipeline run`, calling the OpenAI-compatible endpoint configured in `kb-cli.yaml` (`base_url`, `model`, `timeout_sec`) with the API key read strictly from the environment variable named by `llm.api_key_env`.

#### Scenario: Missing LLM API key environment variable
- **WHEN** `--with-llm` is passed while the configured `api_key_env` environment variable is unset
- **THEN** the CLI fails with a clear configuration error and exit code `1` without mutating published documents

### Requirement: Pre-Redaction Enforcement and Failure Isolation
The system SHALL execute LLM calls only after `ingest` redaction has completed, and mark any item whose LLM call times out or returns invalid schema as `failed` without overwriting existing published `doc.md` or `doc.meta.json`.

#### Scenario: LLM timeout preserves published document
- **WHEN** an LLM enhancement call times out during `kb-cli normalize --with-llm`
- **THEN** the item is marked `failed` in `sources/sync-state.json`, existing published files remain untouched, and subsequent runs retry only unfinished items
