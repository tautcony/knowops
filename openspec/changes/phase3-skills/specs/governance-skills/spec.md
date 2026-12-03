## ADDED Requirements

### Requirement: Six Governance Skill Definitions
The system SHALL provide six thin-rule `SKILL.md` files under `skills/governance/` (`gov-sync`, `gov-ingest`, `gov-normalize`, `gov-meta`, `gov-validate`, `gov-index`) that invoke `kb-cli` with `--json` without duplicating CLI logic in standalone scripts.

#### Scenario: Governance skills map directly to kb-cli subcommands
- **WHEN** an Agent loads any `skills/governance/gov-*/SKILL.md`
- **THEN** the skill specifies the exact `kb-cli <subcommand> --json` invocation, human-lock / `curated` preservation rules, and remediation guidance on non-zero exit codes (such as exit code `2` or `3`)
