# kb-validation Specification

## Purpose

Enforces read-only schema, taxonomy, section line range, relation integrity, and redaction-leak validation gates over the knowledge base.

## Requirements

### Requirement: Read-Only Contract and Quality Gate Validation
The system SHALL validate all or a specified document via `kb-cli validate [--doc <id>] [--strict]` in strict read-only mode, writing results to `reports/validation-report.json` without mutating any `doc.meta.json` or `revision`.

#### Scenario: Validating schema and taxonomy combination
- **WHEN** `kb-cli validate --strict` inspects a document whose `category` and `scenario` pair is invalid in `rules/taxonomy.yaml`
- **THEN** validation reports an error in `reports/validation-report.json`, exits with code `2`, and leaves all `doc.meta.json` files unmodified

### Requirement: Broken Relation, Section Line, and Redaction Leak Checks
The system SHALL check `sections[].start_line <= end_line` within file bounds, `source.git` presence when `source_type == "git"`, `relations[].target_doc_id` existence, and unredacted secret patterns in `kb/docs/`.

#### Scenario: Detecting unredacted secret or broken relation
- **WHEN** `kb-cli validate --strict` finds a `doc.md` containing a plaintext secret pattern or a `relations` entry targeting a non-existent `doc_id`
- **THEN** it records the specific violation and exits with code `2`
