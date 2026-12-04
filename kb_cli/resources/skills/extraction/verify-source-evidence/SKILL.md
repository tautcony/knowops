---
name: verify-source-evidence
description: Verify that every extracted fact or conflict cites exact input_id, line range, and verbatim quote from the task snapshot.
---

# Verify Source Evidence

Before emitting final candidate JSON, verify every item against the snapshot files:

## Checklist

1. Every `fact` and `conflict` MUST have at least one entry in `evidences`.
2. Each evidence entry MUST specify:
   - `input_id`: matching one of the provided snapshot inputs.
   - `start_line` and `end_line`: 1-based inclusive line numbers within the snapshot file.
   - `quote`: verbatim text appearing within `start_line..end_line` of that snapshot file.
3. If a claim cannot be verified with an exact quote and line range, downgrade it to `open_question` or remove it.
4. Ensure at least one valid item is present in `items`.

## Verification Script (Required)

Do NOT write ad-hoc inline Python scripts to check or fix quotes. Run the bundled verification script from the snapshot directory:

```bash
python3 .agents/skills/verify-source-evidence/scripts/verify_candidate.py candidate.json
```

If you need to normalize `quote` fields to match exact `start_line..end_line` slices, pass `--fix-quotes`:

```bash
python3 .agents/skills/verify-source-evidence/scripts/verify_candidate.py candidate.json --fix-quotes
```
