"""End-to-end deterministic governance pipeline: sync -> ingest -> normalize -> meta -> validate -> index."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.index import run_index
from kb_cli.core.ingest import ingest_items
from kb_cli.core.meta import apply_meta_items
from kb_cli.core.normalize import normalize_items
from kb_cli.core.sources import load_sync_state, save_sync_state
from kb_cli.core.sync import sync_sources
from kb_cli.core.validate import validate_docs


def run_pipeline(
    root: Path,
    *,
    source_id: str | None = None,
    full: bool = False,
) -> dict[str, Any]:
    """Execute sync -> ingest -> normalize -> meta -> validate -> index with recovery and watermarks."""
    sync_rep = sync_sources(root, source_id=source_id, full=full)
    ingest_rep = ingest_items(root, changed=True)
    norm_rep = normalize_items(root, changed=True)
    meta_rep = apply_meta_items(root, changed=True, mark_committing=True)

    # Validate all documents in read-only mode
    validate_rep = validate_docs(root, strict=True)

    # Index and export catalog.json
    index_rep = run_index(root, rebuild=False)

    # Mark committed items done & advance processed_commit_sha if no failed items
    state = load_sync_state(root)
    proposed_set = set(meta_rep.get("proposed") or [])
    for sid, src_state in (state.get("sources") or {}).items():
        if source_id and sid != source_id:
            continue
        has_failed = False
        for item in (src_state.get("items") or {}).values():
            did = item.get("doc_id")
            if did in proposed_set:
                item["status"] = "pending_merge"
                item["updated_at"] = utc_now_iso()
            elif item.get("status") in ("pending", "committing") and did in set(meta_rep.get("updated") or []):
                item["status"] = "done"
                item["error"] = None
                item["updated_at"] = utc_now_iso()
            if item.get("status") == "failed":
                has_failed = True

        if not has_failed and src_state.get("fetched_commit_sha"):
            src_state["processed_commit_sha"] = src_state["fetched_commit_sha"]

    save_sync_state(root, state)

    result = {
        "sync": sync_rep,
        "ingest": ingest_rep,
        "normalize": norm_rep,
        "meta": meta_rep,
        "validate": validate_rep,
        "index": index_rep,
    }

    if proposed_set:
        raise KBError(
            code="HUMAN_LOCK_CONFLICT",
            message=f"Pending human-lock merge conflicts for doc(s): {', '.join(sorted(proposed_set))}. Run 'kb-cli merge'.",
            exit_code=EXIT_MERGE_CONFLICT,
            details=result,
        )

    return result
