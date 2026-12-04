"""Persist normalized LLM tag suggestions into ``doc.meta.json`` payloads.

Shared by the extraction worker (`apply_validated_candidate`) and the Web merge
endpoint so both paths honor `curated.excluded_tags` identically.
"""

from __future__ import annotations

from typing import Any

from kb_cli.core.extraction.validator import collect_suggested_tags
from kb_cli.core.tags import excluded_tag_set


def apply_suggested_tags(
    meta: dict[str, Any],
    candidate: dict[str, Any],
    taxonomy: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Write ``llm_tags`` / ``llm_tag_details`` from a validated candidate.

    Missing suggestions leave the existing values untouched so older candidates that
    never emitted tags do not wipe earlier results. Human exclusions always win.
    """
    items = candidate.get("items") or []
    has_item_tags = any(isinstance(it, dict) and it.get("tags") for it in items)
    if candidate.get("suggested_tags") is None and not has_item_tags:
        return list(meta.get("llm_tags") or []), list(meta.get("llm_tag_details") or [])

    llm_tags, details = collect_suggested_tags(candidate, taxonomy)
    excluded = excluded_tag_set(meta, taxonomy)
    kept = [t for t in llm_tags if t.lower() not in excluded]
    kept_set = set(kept)
    kept_details = [d for d in details if d["tag"] in kept_set]

    if kept:
        meta["llm_tags"] = kept
    else:
        meta.pop("llm_tags", None)
    if kept_details:
        meta["llm_tag_details"] = kept_details
    else:
        meta.pop("llm_tag_details", None)
    return kept, kept_details
