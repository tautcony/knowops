"""Human-lock merge conflict resolution and document review state transitions."""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.io_utils import atomic_write_json
from kb_cli.core.search.index import run_index
from kb_cli.core.pipeline.meta import compute_body_hash, extract_sections
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state
from kb_cli.core.redact import detect_unredacted_secrets
from kb_cli.core.tags import normalize_llm_tags


def _mark_doc_done_in_source(src_state: dict[str, Any], doc_id: str) -> None:
    now = utc_now_iso()
    for frec in (src_state.get("files") or {}).values():
        units = frec.get("units") or {}
        for urec in units.values():
            if urec.get("doc_id") == doc_id:
                urec["status"] = "done"
                urec["updated_at"] = now
        if frec.get("doc_id") == doc_id or (
            units and all(u.get("status") in ("done", "deleted") for u in units.values())
        ):
            if frec.get("status") == "pending_merge" or frec.get("doc_id") == doc_id:
                frec["status"] = "done"
                frec["updated_at"] = now


def merge_doc(
    root: Path,
    *,
    doc_id: str,
    diff: bool = False,
    accept_proposed: bool = False,
    keep_human: bool = False,
    custom_content: str | None = None,
) -> dict[str, Any]:
    ddir = find_doc_dir(root, doc_id)
    if not ddir:
        raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)

    md_path = ddir / "doc.md"
    meta_path = ddir / "doc.meta.json"
    prop_md_path = ddir / "doc.md.proposed"
    prop_meta_path = ddir / "doc.meta.proposed.json"

    if not prop_md_path.is_file() and not prop_meta_path.is_file():
        raise KBError(
            code="NO_PROPOSED_CHANGES",
            message=f"No pending .proposed files found for '{doc_id}'.",
            exit_code=EXIT_ERROR,
        )

    current_md = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
    proposed_md = prop_md_path.read_text(encoding="utf-8") if prop_md_path.is_file() else current_md
    current_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    proposed_meta = json.loads(prop_meta_path.read_text(encoding="utf-8")) if prop_meta_path.is_file() else current_meta

    if diff or (not accept_proposed and not keep_human and custom_content is None):
        udiff = "".join(
            difflib.unified_diff(
                current_md.splitlines(keepends=True),
                proposed_md.splitlines(keepends=True),
                fromfile="doc.md (current)",
                tofile="doc.md.proposed",
            )
        )
        return {
            "doc_id": doc_id,
            "action": "diff",
            "revision": (current_meta.get("governance") or {}).get("revision", 1),
            "diff": udiff,
        }

    if accept_proposed and keep_human:
        raise KBError(
            code="INVALID_ARGUMENTS",
            message="Cannot specify both --accept-proposed and --keep-human.",
            exit_code=EXIT_ERROR,
        )

    new_rev = int((current_meta.get("governance") or {}).get("revision", 1)) + 1

    if accept_proposed or custom_content is not None:
        final_md = custom_content if custom_content is not None else proposed_md
        if custom_content is not None:
            findings = detect_unredacted_secrets(final_md)
            if findings:
                raise KBError(
                    code="REDACTION_LEAK",
                    message="Unredacted secrets detected; persistence blocked.",
                    exit_code=EXIT_ERROR,
                )
        if "curated" in current_meta:
            proposed_meta["curated"] = current_meta["curated"]
        if "relations" in current_meta:
            proposed_meta["relations"] = current_meta["relations"]
        # LLM-derived tags are owned by the extraction pipeline; an upstream document
        # replacement (e.g. new commit) must not silently drop them.
        normalized_llm = normalize_llm_tags(current_meta, load_taxonomy(root))
        if normalized_llm:
            proposed_meta["llm_tags"] = normalized_llm
        proposed_meta.pop("llm_tag_details", None)
        proposed_meta["governance"]["revision"] = new_rev
        proposed_meta["governance"]["machine_body_hash"] = compute_body_hash(proposed_md)
        proposed_meta["governance"].pop("lock_human_edits", None)
        if custom_content is not None:
            proposed_meta["sections"] = extract_sections(final_md)
        if current_meta["governance"].get("status") == "published":
            proposed_meta["governance"]["update_state"] = "needs_review"

        md_tmp = ddir / "doc.md.tmp"
        md_tmp.write_text(final_md, encoding="utf-8")
        atomic_write_json(meta_path, proposed_meta)
        os.replace(md_tmp, md_path)

        if prop_md_path.is_file():
            prop_md_path.unlink()
        if prop_meta_path.is_file():
            prop_meta_path.unlink()

        state = load_sync_state(root)
        for src_state in (state.get("sources") or {}).values():
            _mark_doc_done_in_source(src_state, doc_id)
        save_sync_state(root, state)
        run_index(root, rebuild=False)

        return {
            "doc_id": doc_id,
            "action": "custom" if custom_content is not None else "accept_proposed",
            "revision": new_rev,
        }

    # --keep-human
    prop_hash = (proposed_meta.get("source") or {}).get("content_hash")
    skey = (proposed_meta.get("source") or {}).get("source_key") or (current_meta.get("source") or {}).get("source_key")
    sid = (current_meta.get("source") or {}).get("source_id")

    current_meta["governance"]["revision"] = new_rev
    atomic_write_json(meta_path, current_meta)

    if prop_md_path.is_file():
        prop_md_path.unlink()
    if prop_meta_path.is_file():
        prop_meta_path.unlink()

    state = load_sync_state(root)
    if sid and sid in (state.get("sources") or {}):
        src_state = state["sources"][sid]
        if skey and prop_hash:
            src_state.setdefault("ignored_hashes", {})[skey] = prop_hash
        _mark_doc_done_in_source(src_state, doc_id)
    save_sync_state(root, state)
    run_index(root, rebuild=False)

    return {
        "doc_id": doc_id,
        "action": "keep_human",
        "revision": new_rev,
        "ignored_hash": prop_hash,
    }


def set_review_status(meta: dict[str, Any], status: str) -> None:
    valid_statuses = ("draft", "reviewed", "published", "deprecated")
    if status not in valid_statuses:
        raise KBError(code="INVALID_STATUS", message=f"Invalid status '{status}'. Must be one of {valid_statuses}.")

    gov = meta.setdefault("governance", {})
    gov["status"] = status
    if status in ("reviewed", "published"):
        gov["update_state"] = "synced"
        meta.setdefault("curated", {})["reviewed_at"] = utc_now_iso()


def review_doc(
    root: Path,
    *,
    doc_id: str,
    status: str | None = None,
    note: str | None = None,
    owner: str | None = None,
    lock: bool = False,
    unlock: bool = False,
) -> dict[str, Any]:
    if lock and unlock:
        raise KBError(code="INVALID_ARGUMENTS", message="Cannot specify both --lock and --unlock.", exit_code=EXIT_ERROR)
    ddir = find_doc_dir(root, doc_id)
    if not ddir:
        raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)

    meta_path = ddir / "doc.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    gov = meta.setdefault("governance", {})

    if status is not None:
        set_review_status(meta, status)

    if owner is not None:
        gov["owner"] = owner

    if lock:
        gov["lock_human_edits"] = True
    elif unlock:
        gov["lock_human_edits"] = False

    if note is not None:
        curated = meta.setdefault("curated", {})
        curated["notes"] = note

    gov["revision"] = int(gov.get("revision", 1)) + 1
    atomic_write_json(meta_path, meta)
    run_index(root, rebuild=False)

    return {
        "doc_id": doc_id,
        "status": gov["status"],
        "update_state": gov["update_state"],
        "lock_human_edits": bool(gov.get("lock_human_edits", False)),
        "owner": gov.get("owner"),
        "revision": gov["revision"],
    }
