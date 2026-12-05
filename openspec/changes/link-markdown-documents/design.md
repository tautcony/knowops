# Design

## Context

The index reads each committed document body to compute its base fingerprint. Document details, the graph and CLI traversal already consume the `doc_relations` projection.

## Goals / Non-Goals

- Resolve explicit Markdown links using committed source paths and indexed document IDs.
- Maintain the projection during scoped updates and full rebuilds.
- Keep Markdown preview navigation and extraction workflow semantics outside this change.

## Decisions

- Parse CommonMark link tokens from the base body with markdown-it-py. Cache normalized destinations and the original source-relative file path in `docs_meta` so a target-only update can resolve inbound links without rereading other document files.
- Resolve source paths within a source ID. Resolve explicit application paths by document ID across sources. Match exact paths after URL decoding and lexical normalization. Require a unique active target.
- Reconcile the derived edges in the same SQLite transaction after the document rows are current. Store the origin separately from status. Markdown edges have origin `markdown` and status `resolved`, while metadata edges retain `draft` or `confirmed` status. Existing metadata edges take precedence.
- The document details and graph APIs expose `origin` and `readonly` for every edge. The mutation API manages the metadata entry. Once an edit completes, the graph refreshes its projection so a body link can reappear after removal of its metadata override.
- Apply idempotent column migrations and backfill previously indexed documents on the next full-workspace index refresh.

## Risks / Trade-offs

A file split into multiple indexed documents may have no unique path target. An explicit application path can select a specific document in this case.
