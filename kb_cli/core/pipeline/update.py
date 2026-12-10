"""Explicit document source replacement and archival (kb-cli update)."""

from __future__ import annotations

import json
import shutil
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from kb_cli.core.doc_utils import find_doc_dir, sha256_file, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.search.index import run_index
from kb_cli.core.pipeline.ingest import SourceOrigin, ingest_items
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
    old_raw = Path(old_src["raw_path"]) if old_src.get("raw_path") else None
    if old_raw is not None and not old_raw.is_absolute():
        old_raw = root / old_raw
    previous_doc = (ddir / "doc.md").read_bytes() if (ddir / "doc.md").is_file() else None

    original_state = load_sync_state(root)
    state = deepcopy(original_state)
    tracked_file = None
    tracked_unit = None
    for src_state in (state.get("sources") or {}).values():
        for frec in (src_state.get("files") or {}).values():
            for urec in (frec.get("units") or {}).values():
                if urec.get("doc_id") == doc_id:
                    tracked_file = frec
                    tracked_unit = urec
                    break
            if tracked_file is None and frec.get("doc_id") == doc_id:
                tracked_file = frec
            if tracked_file is not None:
                break
        if tracked_file is not None:
            break
    found_in_state = tracked_file is not None
    if tracked_file is not None:
        now = utc_now_iso()
        tracked_file.update(
            raw_path=str(src_file),
            rel_path=src_file.name,
            content_hash=sha256_file(src_file),
            status="pending",
            error=None,
            updated_at=now,
        )
        if tracked_unit is not None:
            tracked_unit.update(status="pending", error=None, updated_at=now)
        save_sync_state(root, state)

    scratch_parent = root / ".kb-cli"
    scratch_parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="update-", dir=scratch_parent) as work_dir:
        staging_root = Path(work_dir)
        try:
            if found_in_state:
                ingest_result = ingest_items(root, doc_id=doc_id, staging_root=staging_root, defer_deprecation=True)
            else:
                doc_type = f"{existing_meta['category']}/{existing_meta['scenario']}"
                origin = SourceOrigin(
                    source_id=old_src.get("source_id") or "manual",
                    source_type=old_src.get("source_type") or "local_dir",
                    source_key=old_src.get("source_key") or f"manual:{src_file.name}",
                )
                ingest_result = ingest_items(
                    root,
                    doc_id=doc_id,
                    path=src_file,
                    doc_type=doc_type,
                    source_origin=origin,
                    staging_root=staging_root,
                )

            if doc_id not in ingest_result["doc_ids"]:
                failures = ingest_result["failed"]
                message = failures[0]["error"] if failures else "The file did not produce a replacement for this document."
                raise KBError(code="INGEST_FAILED", message=message, details=ingest_result)
            normalize_items(root, doc_id=doc_id, staging_root=staging_root)
        except Exception as exc:
            if found_in_state:
                save_sync_state(root, original_state)
            if isinstance(exc, KBError):
                raise
            raise KBError(code="INGEST_FAILED", message=str(exc)) from exc

        try:
            meta_rep = apply_meta_items(
                root, doc_id=doc_id, staging_root=staging_root, mark_committing=True, force=force, validate=True,
            )
        except KBError as exc:
            if found_in_state and exc.code == "VALIDATION_FAILED":
                save_sync_state(root, original_state)
            raise

    from kb_cli.core.paths import archive_dir as kb_archive_dir

    archive_path: Path | None = None
    archive_dir = kb_archive_dir(root) / doc_id
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if old_raw and old_raw.is_file():
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_path = archive_dir / f"{ts}_{old_raw.name}"
        shutil.copy2(old_raw, archive_path)
    elif previous_doc is not None:
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_path = archive_dir / f"{ts}_doc.md"
        archive_path.write_bytes(previous_doc)

    proposed_set = set(meta_rep.get("proposed") or [])
    if doc_id in proposed_set:
        if found_in_state:
            state = load_sync_state(root)
            now = utc_now_iso()
            for src_state in (state.get("sources") or {}).values():
                for frec in (src_state.get("files") or {}).values():
                    for urec in (frec.get("units") or {}).values():
                        if urec.get("doc_id") == doc_id:
                            urec["status"] = "pending_merge"
                            urec["updated_at"] = now
                    if frec.get("doc_id") == doc_id:
                        frec["status"] = "pending_merge"
                        frec["updated_at"] = now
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

    index_rep = run_index(root, doc_id=doc_id, rebuild=False)
    if found_in_state:
        state = load_sync_state(root)
        now = utc_now_iso()
        for src_state in (state.get("sources") or {}).values():
            for frec in (src_state.get("files") or {}).values():
                for urec in (frec.get("units") or {}).values():
                    if urec.get("doc_id") == doc_id:
                        urec["status"] = "done"
                        urec["error"] = None
                        urec["updated_at"] = now
                if frec.get("doc_id") == doc_id:
                    frec["status"] = "done"
                    frec["error"] = None
                    frec["updated_at"] = now
        save_sync_state(root, state)

    return {
        "doc_id": doc_id,
        "archived_to": str(archive_path) if archive_path else None,
        "forced": force,
        "updated": meta_rep.get("updated") or [],
        "index": index_rep,
    }
