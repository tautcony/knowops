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
4. Output valid JSON matching the candidate schema (`schema_version: "1.0"`, `items: [...]`) to `candidate.json` in the snapshot root.
5. Check `inputs/manifest.json` for available `input_id` values (`primary`, `source_raw`, etc.) and verify `candidate.json` with `.agents/skills/verify-source-evidence/scripts/verify_candidate.py` instead of writing ad-hoc Python scripts.

## Tags

6. Emit document-level `suggested_tags` and optional per-item `items[].tags`, using the controlled taxonomy in `tag_taxonomy.json` at the snapshot root:
   - Format is lowercase `<namespace>:<value>`, e.g. `role:ops`, `ops:config`, `req:interface_contract`, `topic:clock_skew`.
   - Prefer values enumerated under `tag_taxonomy.<namespace>.values`; `tag_aliases` entries are normalized automatically.
   - `suggested_tags` accepts strings or `{"tag": "...", "confidence": 0.0-1.0, "reason": "..."}` objects.
   - Only tag what the evidence supports. Omit tags when unsure instead of guessing, and never invent `topic:` tags from generic words.
