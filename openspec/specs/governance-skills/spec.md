# governance-skills Specification

## Purpose

Defines thin-rule governance skills that map knowledge base ingestion, normalization, metadata extraction, validation, and indexing workflows to deterministic kb-cli commands.

## Requirements

### Requirement: Six Governance Skill Definitions
The system SHALL provide six thin-rule `SKILL.md` files under `skills/governance/` (`gov-sync`, `gov-ingest`, `gov-normalize`, `gov-meta`, `gov-validate`, `gov-index`) that invoke deterministic `kb-cli` commands with `--json` (routing by knowledge type format and `codegraph_enabled` in `gov-ingest`, keeping `gov-normalize` and `gov-meta` deterministic, and directing enhancement requests to `kb-cli enhance submit` or `pipeline run --with-llm`).

#### Scenario: Governance skills map directly to deterministic kb-cli subcommands
- **WHEN** an Agent loads any `skills/governance/gov-*/SKILL.md`
- **THEN** the skill specifies the exact deterministic `kb-cli <subcommand> --json` invocation, human-lock / `curated` preservation rules, and remediation guidance on non-zero exit codes (such as exit code `2` or `3`)
