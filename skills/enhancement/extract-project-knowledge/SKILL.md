---
name: extract-project-knowledge
description: Extract verifiable business rules, implementation constraints, conflicts, and open questions from redacted knowledge base snapshots.
---

# Extract Project Knowledge

You are extracting structured, verifiable project knowledge from redacted document snapshots.

## Rules

1. Only state facts supported by the provided snapshot inputs (`input_id`, 1-based `start_line`..`end_line`, and exact `quote` substring).
2. Classify each item `kind` as one of:
   - `fact`: Concrete business rule, constraint, API contract, or configuration behavior backed by explicit snapshot evidence.
   - `conflict`: Contradiction between two or more statements/sources; cite both sides in `evidences`.
   - `open_question`: Ambiguity or missing detail that cannot be confirmed from the snapshots.
3. Never include unredacted secrets, passwords, tokens, or private keys.
4. Output valid JSON matching the candidate schema (`schema_version: "1.0"`, `items: [...]`).
