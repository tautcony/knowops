# rich-doc-parsers Specification

## Purpose

Provides dedicated rich document and domain parsers, multi-section/multi-sheet splitting with incremental updates, and category-scoped deterministic template reprocessing.

## Requirements

### Requirement: Rich Document and Domain Parser Plugins
The system SHALL implement and register all parsers in `kb_cli/parsers/` on a unified `BaseParser` interface returning typed `ParsedUnit` records (`content`, `content_kind`, `redacted_count`), with each parser declaring its own `supported_extensions` and code fence languages. Format routing SHALL resolve exclusively from the parser registry and `rules/taxonomy.yaml` (`parsers[].formats`) without hardcoded extension allowlists in core utilities, and diagram assets SHALL be localized into `assets/` with relative `./assets/<name>` links.

#### Scenario: Parsing OpenAPI and Excel data dictionary files
- **WHEN** `kb-cli ingest` processes an OpenAPI JSON/YAML under `online_api` and an `.xlsx` under `data_dictionary`
- **THEN** each file is routed by its extension via the parser registry and `rules/taxonomy.yaml` to the configured `BaseParser` and produces structured output without recording it as `unsupported`

#### Scenario: Registering a new parser requires no core allowlist edits
- **WHEN** a new `BaseParser` subclass declares `supported_extensions` and is registered and mapped in `rules/taxonomy.yaml`
- **THEN** `sync` and `ingest` accept and route matching files without modifying hardcoded extension sets or language maps

### Requirement: Multi-Section and Multi-Sheet Document Splitting
The system SHALL split large multi-section documents and multi-sheet Excel workbooks into child documents tracked under the parent source record, reprocessing child documents when either `content_hash` or `pipeline_version` changes and marking deleted sections/sheets as `deprecated`.

#### Scenario: Updating one sheet in a multi-sheet Excel workbook
- **WHEN** only Sheet2 of a 3-sheet Excel data dictionary changes and Sheet3 is removed while `pipeline_version` is unchanged
- **THEN** Sheet1 is skipped, Sheet2 is reprocessed, and Sheet3's document is marked `deprecated`

#### Scenario: Rule upgrade refreshes unchanged split child units
- **WHEN** `pipeline_version` changes while a multi-sheet Excel file's raw bytes remain identical
- **THEN** all active child documents are reprocessed while preserving their existing `doc_id` values

### Requirement: Category-Scoped Template Reprocessing
The system SHALL support `kb-cli normalize --reprocess [--category <c1,c2>]` to re-render existing documents deterministically against upgraded templates by passing normalized output through `meta` validation and commit/conflict handling rather than writing `kb/docs/` or `.proposed` files directly from `normalize`.

#### Scenario: Reprocessing product_doc after template update
- **WHEN** `kb-cli normalize --reprocess --category product_doc` runs
- **THEN** only `product_doc` documents are re-normalized deterministically, validation executes before commit, and human-locked documents produce `.proposed` drafts through the standard `meta` path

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
