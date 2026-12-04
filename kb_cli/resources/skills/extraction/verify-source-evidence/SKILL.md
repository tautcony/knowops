---
name: verify-source-evidence
description: Review a kb-cli extraction candidate against redacted document and code snapshots. Verify that citations resolve and support the claims, then repair unsupported conclusions or evidence.
---

# Verify Source Evidence

Review the candidate before returning it to the Worker. A verbatim citation establishes where text occurs. The review also establishes what that text supports.

## Verify the citation

1. Resolve every `input_id` through `inputs/manifest.json`. Open the listed file in the snapshot, including the original-format code snapshot when cited.
2. Check that `start_line` and `end_line` are 1-based inclusive integers within that file. Count physical snapshot lines, including blank lines and fences. Verify that `quote` is a non-blank verbatim substring of the cited span. Preserve indentation, punctuation, and redaction markers. Split disjoint spans into separate citations.
3. Check that `items` is non-empty, each item has a valid `kind` and meaningful `title` and `content`, and tags follow `tag_taxonomy.json` when supplied. Verify all provided citations, including context attached to an `open_question`.

## Verify what the citation supports

- For a `fact`, walk from the evidence to the claim. Check that the evidence covers the material scope, threshold, exception, or outcome. For code, read the controlling guard and follow the cited path. A nearby return statement may belong to a different branch. Check default values, effective overrides, and the distinction between a call and its eventual outcome. For documents, verify the relevant heading, table context, and footnote. Preserve the source's status and scope.
- For a `conflict`, verify each side separately and check that they disagree about the same case. If a version, environment, input, or exception explains the difference, describe the scoped rules. If one source is silent about the disputed case or the relationship is unclear, cite the available context in an `open_question`.
- For an `open_question`, state the missing evidence and what it would resolve. Assertions about missing implementation require evidence of the relevant scope. Phrase snapshot gaps as questions about behavior outside the available evidence.

Repair an incorrect location by locating the passage that actually supports the claim. When the passage supports a narrower claim, narrow the wording. Turn material unresolved points into concrete questions, or remove redundant or unsupported items. Retain at least one valid item, preserve redaction markers, and omit any exposed secrets.

## Run the bundled check

When file writing and shell execution are available, run the helper from the snapshot root after the review:

```bash
python3 .agents/skills/verify-source-evidence/scripts/verify_candidate.py candidate.json
```

Read reported item and evidence indices, repair the candidate, and rerun until it passes. The helper checks structure, tag syntax, and citation locations, and permits whitespace-normalized quotes. Verify exact quote text and claim support by reading the cited spans. Use `--fix-quotes` only when each cited range has already been checked for relevance and can be quoted in full, because it replaces quotes with the full lines of their existing ranges. If the helper cannot run, complete the checks by reading the snapshot and return the verified JSON through the available output path.
