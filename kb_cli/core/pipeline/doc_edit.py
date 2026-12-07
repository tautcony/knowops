"""Core document editing operations (human Web edits preserving source/machine baselines)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.extraction.state import compute_llm_processing_state
from kb_cli.core.io_utils import atomic_write_json, atomic_write_text
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.merge_review import set_review_status
from kb_cli.core.pipeline.meta import extract_sections
from kb_cli.core.redact import detect_unredacted_secrets
from kb_cli.core.search.index import run_index
from kb_cli.core.tags import normalize_llm_tags, normalize_tag


def _normalize_tags_list(raw_tags: list[str], taxonomy: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in raw_tags:
        s = str(raw or "").strip()
        if not s:
            continue
        norm = normalize_tag(s, taxonomy)
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out


def update_doc(
    root: Path,
    *,
    doc_id: str,
    expected_revision: int,
    content: str | None = None,
    title: str | None = None,
    category: str | None = None,
    scenario: str | None = None,
    tags: list[str] | None = None,
    owner: str | None = None,
    status: str | None = None,
    curated_notes: str | None = None,
    extra_tags: list[str] | None = None,
    excluded_tags: list[str] | None = None,
    llm_tags: list[Any] | None = None,
) -> dict[str, Any]:
    """Edit doc.md and/or doc.meta.json under workspace_lock, keeping source.content_hash and machine_body_hash immutable."""
    with workspace_lock(root, exclusive=True):
        ddir = find_doc_dir(root, doc_id)
        if not ddir or not (ddir / "doc.meta.json").is_file():
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)

        meta_path = ddir / "doc.meta.json"
        md_path = ddir / "doc.md"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        original_meta = json.loads(json.dumps(meta))
        gov = meta.get("governance") or {}
        current_rev = int(gov.get("revision", 1))
        if expected_revision != current_rev:
            raise KBError(
                code="REVISION_CONFLICT",
                message=f"Document revision mismatch: expected {expected_revision}, current is {current_rev}.",
                exit_code=EXIT_MERGE_CONFLICT,
                details={"current_revision": current_rev},
            )

        current_md = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
        new_md = content if content is not None else current_md
        if content is not None:
            findings = detect_unredacted_secrets(new_md)
            if findings:
                raise KBError(
                    code="REDACTION_LEAK",
                    message="Unredacted secrets detected; persistence blocked.",
                    exit_code=EXIT_ERROR,
                    details={
                        "findings": [
                            {"rule_type": f.rule_type, "line_no": f.line_no, "snippet": f.snippet}
                            for f in findings
                        ]
                    },
                )

        if title is not None:
            meta["title"] = title
        if category is not None:
            meta["category"] = category
        if scenario is not None:
            meta["scenario"] = scenario
        taxonomy = load_taxonomy(root)
        if tags is not None:
            meta["tags"] = _normalize_tags_list(tags, taxonomy)
        if owner is not None and gov.get("owner") != owner:
            meta.setdefault("governance", {})["owner"] = owner

        curated_updates: dict[str, Any] = {}
        if curated_notes is not None:
            findings = detect_unredacted_secrets(curated_notes)
            if findings:
                raise KBError(
                    code="REDACTION_LEAK",
                    message="Unredacted secrets detected; persistence blocked.",
                    exit_code=EXIT_ERROR,
                )
            curated_updates["notes"] = curated_notes
        if extra_tags is not None:
            curated_updates["extra_tags"] = _normalize_tags_list(extra_tags, taxonomy)
        if excluded_tags is not None:
            curated_updates["excluded_tags"] = _normalize_tags_list(excluded_tags, taxonomy)
        if curated_updates:
            curated = meta.setdefault("curated", {})
            curated.update(curated_updates)

        if llm_tags is not None:
            normalized_llm = normalize_llm_tags({"llm_tags": llm_tags}, taxonomy)
            if normalized_llm:
                meta["llm_tags"] = normalized_llm
            else:
                meta.pop("llm_tags", None)
            meta.pop("llm_tag_details", None)

        if content is not None and new_md != current_md:
            if (meta.get("governance") or gov).get("status") in ("reviewed", "published"):
                meta.setdefault("governance", {}).update({"update_state": "needs_review"})

        if status is not None:
            set_review_status(meta, status)

        content_changed = new_md != current_md
        meta_changed = meta != original_meta
        if not content_changed and not meta_changed:
            return {
                "ok": True,
                "doc_id": doc_id,
                "revision": current_rev,
                "changed": False,
                "tags": original_meta.get("tags") or [],
                "meta": original_meta,
                "llm_processing_state": compute_llm_processing_state(original_meta, current_md, doc_dir=ddir),
            }

        new_rev = current_rev + 1
        meta.setdefault("governance", {})["revision"] = new_rev
        meta["governance"]["updated_at"] = utc_now_iso()
        if content is not None:
            meta["sections"] = extract_sections(new_md)
            atomic_write_text(md_path, new_md)
        atomic_write_json(meta_path, meta)

        run_index(root, doc_id=doc_id, rebuild=False)
        return {
            "ok": True,
            "doc_id": doc_id,
            "revision": new_rev,
            "changed": True,
            "tags": meta.get("tags") or [],
            "meta": meta,
            "llm_processing_state": compute_llm_processing_state(meta, new_md, doc_dir=ddir),
        }
