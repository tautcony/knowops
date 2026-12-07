"""Persist normalized LLM tag suggestions into ``doc.meta.json`` payloads.

Used by core publication so automatic and manual approval honor
`curated.excluded_tags` identically.
"""

from __future__ import annotations

from typing import Any

from kb_cli.core.extraction.validator import collect_suggested_tags
from kb_cli.core.tags import excluded_tag_set, normalize_llm_tags


def apply_suggested_tags(
    meta: dict[str, Any],
    candidate: dict[str, Any],
    taxonomy: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Write structured ``llm_tags`` from a validated candidate.

    Missing suggestions leave the existing values untouched so older candidates that
    never emitted tags do not wipe earlier results. Human exclusions always win.
    """
    items = candidate.get("items") or []
    has_item_tags = any(isinstance(it, dict) and it.get("tags") for it in items)
    if candidate.get("suggested_tags") is None and not has_item_tags:
        existing = normalize_llm_tags(meta, taxonomy)
        return [d["tag"] for d in existing], existing

    llm_tags, details = collect_suggested_tags(candidate, taxonomy)
    excluded = excluded_tag_set(meta, taxonomy)
    kept = [t for t in llm_tags if t.lower() not in excluded]
    detail_by_tag = {d["tag"]: d for d in details}
    kept_details = [detail_by_tag.get(t, {"tag": t}) for t in kept]

    if kept_details:
        meta["llm_tags"] = kept_details
    else:
        meta.pop("llm_tags", None)
    meta.pop("llm_tag_details", None)
    return kept, kept_details
