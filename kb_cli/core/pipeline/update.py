"""Explicit document source replacement and archival (kb-cli update)."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import find_doc_dir, sha256_file, staging_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.search.index import run_index
from kb_cli.core.pipeline.ingest import ingest_items
from kb_cli.core.pipeline.meta import apply_meta_items
from kb_cli.core.pipeline.normalize import normalize_items
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state


def update_document(
    root: Path,
    *,
    doc_id: str,
    new_file: Path,
    force: bool = False,
) -> dict[str, Any]:
    """Bind a new raw source file to an existing doc_id, archiving the prior raw source."""
    src_file = new_file if new_file.is_absolute() else (
        Path.cwd() / new_file if (Path.cwd() / new_file).is_file() else root / new_file
    )
    if not src_file.is_file():
        raise KBError(code="FILE_NOT_FOUND", message=f"Source file not found: {new_file}", exit_code=EXIT_ERROR)

    ddir = find_doc_dir(root, doc_id)
    if not ddir or not (ddir / "doc.meta.json").is_file():
        raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)

    existing_meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    old_src = existing_meta.get("source") or {}
    old_raw_str = old_src.get("raw_path")

    # 1. Archive previous raw source (or doc.md fallback) under kb/sources/archive/<doc_id>/
    archive_dir = root / "kb" / "sources" / "archive" / doc_id
    archive_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_path: Path | None = None
    if old_raw_str and Path(old_raw_str).is_file():
        old_raw = Path(old_raw_str)
        archive_path = archive_dir / f"{ts}_{old_raw.name}"
        shutil.copy2(old_raw, archive_path)
    elif (ddir / "doc.md").is_file():
        archive_path = archive_dir / f"{ts}_doc.md"
        shutil.copy2(ddir / "doc.md", archive_path)

    # 2. Update sync-state if doc_id is tracked, otherwise ingest directly with preserved source metadata
    state = load_sync_state(root)
    found_in_state = False
    new_hash = sha256_file(src_file)
    for src_state in (state.get("sources") or {}).values():
        for item in (src_state.get("items") or {}).values():
            if item.get("doc_id") == doc_id:
                item["raw_path"] = str(src_file)
                item["rel_path"] = src_file.name
                item["content_hash"] = new_hash
                item["status"] = "pending"
                item["error"] = None
                item["updated_at"] = utc_now_iso()
                found_in_state = True
                break
        if found_in_state:
            break

    if found_in_state:
        save_sync_state(root, state)
        ingest_items(root, doc_id=doc_id)
    else:
        doc_type = f"{existing_meta['category']}/{existing_meta['scenario']}"
        ingest_items(root, doc_id=doc_id, path=src_file, doc_type=doc_type)
        # Preserve original source_id / source_type / source_key in ingested.json
        ing_file = staging_dir(root, doc_id) / "ingested.json"
        if ing_file.is_file():
            payload = json.loads(ing_file.read_text(encoding="utf-8"))
            payload["source_id"] = old_src.get("source_id", payload["source_id"])
            payload["source_type"] = old_src.get("source_type", payload["source_type"])
            payload["source_key"] = old_src.get("source_key", payload["source_key"])
            ing_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 3. Normalize and apply metadata (respecting lock_human_edits unless --force)
    normalize_items(root, doc_id=doc_id)
    meta_rep = apply_meta_items(root, doc_id=doc_id, mark_committing=True, force=force)

    proposed_set = set(meta_rep.get("proposed") or [])
    if doc_id in proposed_set:
        if found_in_state:
            state = load_sync_state(root)
            for src_state in (state.get("sources") or {}).values():
                for item in (src_state.get("items") or {}).values():
                    if item.get("doc_id") == doc_id:
                        item["status"] = "pending_merge"
                        item["updated_at"] = utc_now_iso()
            save_sync_state(root, state)
        raise KBError(
            code="HUMAN_LOCK_CONFLICT",
            message=(
                f"Document '{doc_id}' has lock_human_edits=true; proposed changes written to doc.md.proposed. "
                f"Run 'kb-cli merge {doc_id}' or retry with '--force'."
            ),
            exit_code=EXIT_MERGE_CONFLICT,
            details={
                "doc_id": doc_id,
                "archived_to": str(archive_path) if archive_path else None,
                "proposed": True,
            },
        )

    if found_in_state:
        state = load_sync_state(root)
        for src_state in (state.get("sources") or {}).values():
            for item in (src_state.get("items") or {}).values():
                if item.get("doc_id") == doc_id:
                    item["status"] = "done"
                    item["error"] = None
                    item["updated_at"] = utc_now_iso()
        save_sync_state(root, state)

    index_rep = run_index(root, doc_id=doc_id, rebuild=False)
    return {
        "doc_id": doc_id,
        "archived_to": str(archive_path) if archive_path else None,
        "forced": force,
        "updated": meta_rep.get("updated") or [],
        "index": index_rep,
    }
