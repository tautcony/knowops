# config-center Specification

## Purpose

Provides a comment-preserving YAML configuration center API and visual config editor with revision optimistic locking and cross-file validation.

## Requirements

### Requirement: YAML Config Center with Revision Optimistic Locking
The system SHALL expose `/api/config/{config_id}` (`GET`, `POST /validate`, `PATCH`) for `workspace` (`kb-cli.yaml`), `sources` (`sources/registry.yaml`), and `taxonomy` (`rules/taxonomy.yaml`), computing `config_revision` from file hashes, returning `409 Conflict` on mismatch, validating cross-file references under `.kb-cli.lock`, and atomically writing YAML while preserving comments.

#### Scenario: Saving taxonomy binding with cross-file validation and comment preservation
- **WHEN** a user updates a knowledge type's `enhancement_profile` or parser routing via `/config` with valid `expected_config_revision`
- **THEN** the backend verifies the referenced profile exists in `kb-cli.yaml`, atomically writes `rules/taxonomy.yaml` preserving comments, and returns the updated `config_revision`

#### Scenario: Concurrent YAML edit triggers 409 conflict
- **WHEN** a user edits a YAML file on disk and a stale `/config` tab submits changes with the old `expected_config_revision`
- **THEN** the API returns HTTP `409 Conflict` and preserves the browser draft for comparison without overwriting disk YAML

### Requirement: Visual Config Forms with Monaco Prompt Editor and YAML Diff Preview
The system SHALL render `/config` with four Naive UI form groups (`sources`, `taxonomy`, `enhancement` with `MonacoEditor` for prompt editing, and `search/llm/web`), displaying file path, current `config_revision`, effective scope, and a `MonacoDiffEditor` YAML diff preview before saving.

#### Scenario: Previewing YAML diff before saving config changes
- **WHEN** a user edits a profile prompt in `MonacoEditor` and clicks validate/preview
- **THEN** `POST /api/config/workspace/validate` returns validation status, effective scope, and YAML diff rendered in `MonacoDiffEditor`
