"""Re-evaluate deterministic rule tags on existing kb/docs/ documents."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.pipeline.meta import has_human_body_divergence
from kb_cli.core.search.index import run_index
from kb_cli.core.tags import derive_rule_tags, excluded_tag_set, normalize_tags, scenario_defaults


def retag_docs(root: Path, *, doc_id: str | None = None, force: bool = False) -> dict[str, Any]:
    """Re-evaluate deterministic rule tags directly on docs/ (no staging required)."""
    from kb_cli.core.paths import docs_dir

    taxonomy = load_taxonomy(root)
    docs_root = docs_dir(root)
    if doc_id:
        ddir = find_doc_dir(root, doc_id)
        if not ddir:
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)
        meta_paths = [ddir / "doc.meta.json"]
    else:
        meta_paths = sorted(docs_root.glob("*/*/*/doc.meta.json")) if docs_root.is_dir() else []

    retagged: list[str] = []
    skipped_locked: list[str] = []
    unchanged: list[str] = []

    for meta_path in meta_paths:
        if not meta_path.is_file():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        did = meta.get("doc_id") or meta_path.parent.name
        gov = meta.get("governance") or {}

        md_path = meta_path.parent / "doc.md"
        md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
        if has_human_body_divergence(meta, md_text) and not force:
            skipped_locked.append(did)
            continue
        default_tags = scenario_defaults(
            taxonomy, str(meta.get("category") or ""), str(meta.get("scenario") or "")
        )
        rule_tags = derive_rule_tags(
            title=str(meta.get("title") or ""),
            summary=str(meta.get("summary") or ""),
            text=md_text,
            entities=meta.get("entities") or [],
            taxonomy=taxonomy,
        )
        excluded = excluded_tag_set(meta, taxonomy)
        new_tags = [
            t
            for t in normalize_tags([*default_tags, *rule_tags], taxonomy)
            if t.lower() not in excluded
        ]
        old_tags = list(meta.get("tags") or [])
        if old_tags == new_tags:
            unchanged.append(did)
            continue

        meta["tags"] = new_tags
        gov["revision"] = int(gov.get("revision", 1)) + 1
        gov["updated_at"] = utc_now_iso()
        meta["governance"] = gov
        tmp = meta_path.with_name(meta_path.name + ".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(meta_path)
        retagged.append(did)

    index_result: dict[str, Any] | None = None
    if retagged:
        index_result = run_index(root, rebuild=False)

    return {
        "retagged": retagged,
        "skipped_locked": skipped_locked,
        "unchanged": unchanged,
        "forced": bool(force),
        "index": index_result,
    }
