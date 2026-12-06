# rich-doc-parsers Specification

## Purpose

Provides dedicated rich document and domain parsers, multi-section/multi-sheet splitting with incremental updates, and category-scoped deterministic template reprocessing.

## Requirements

### Requirement: Rich Document and Domain Parser Plugins
The system SHALL implement and register dedicated parsers in `kb_cli/parsers/` matching `rules/taxonomy.yaml` (`doc_office`, `doc_table`, `doc_api`, `doc_diagram`, `log_pattern`, `test_excel`, `test_issue`, `release_log`, `release_artifact`, `release_scan`, `config_kv`), routing files by `parsers[].formats` and localizing diagram assets into `assets/` with relative `./assets/<name>` links.

#### Scenario: Parsing OpenAPI and Excel data dictionary files
- **WHEN** `kb-cli ingest` processes an OpenAPI JSON/YAML under `online_api` and an `.xlsx` under `data_dictionary`
- **THEN** each file is routed by its extension via `rules/taxonomy.yaml` to the configured parser and produces structured Markdown without recording it as `unsupported`

### Requirement: Multi-Section and Multi-Sheet Document Splitting
The system SHALL split large multi-section documents and multi-sheet Excel workbooks into child documents keyed by `source_key + "::" + section_or_table_key`, reprocessing only child documents whose content hash changed and marking deleted sections/sheets as `deprecated`.

#### Scenario: Updating one sheet in a multi-sheet Excel workbook
- **WHEN** only Sheet2 of a 3-sheet Excel data dictionary changes and Sheet3 is removed
- **THEN** Sheet1 is skipped, Sheet2 is reprocessed, and Sheet3's document is marked `deprecated`

### Requirement: Category-Scoped Template Reprocessing
The system SHALL support `kb-cli normalize --reprocess [--category <c1,c2>]` to re-render existing documents deterministically against upgraded templates while respecting `lock_human_edits`, `curated`, and existing enhancement section boundaries.

#### Scenario: Reprocessing product_doc after template update
- **WHEN** `kb-cli normalize --reprocess --category product_doc` runs
- **THEN** only `product_doc` documents are re-normalized deterministically and human-locked documents write `.proposed` drafts instead of overwriting `doc.md`

### Requirement: Valid Parser Routes and Unit Identities

Ingest SHALL reject unknown configured parsers and invalid or duplicate unit keys before staging a source. Each write SHALL record an explicit render mode, and normalize SHALL continue reading historical staged payloads.

#### Scenario: Parse configuration or unit identity is invalid

- **WHEN** a source selects an unregistered parser or returns multiple units with the same key
- **THEN** ingest reports a parsing failure and preserves previously committed documents

### Requirement: Reconcile Documents Across Split Shape Changes

Ingest SHALL retire inactive representations and preserve existing identities for matching source keys, including when run in parallel chunks.

#### Scenario: A previously split workbook has one remaining non-empty worksheet

- **WHEN** the workbook is parsed successfully again
- **THEN** the remaining worksheet retains its existing child identity and removed child documents are deprecated
