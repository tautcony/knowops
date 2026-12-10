"""Document extraction state machine and base_fingerprint helpers."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def _norm_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def _sha256_lf(text: str) -> str:
    return "sha256:" + hashlib.sha256(_norm_lf(text).encode("utf-8")).hexdigest()


def compute_base_fingerprint(
    *,
    category: str,
    scenario: str,
    source_content_hash: str,
    base_md: str,
) -> str:
    """Compute SHA-256 fingerprint from category/scenario, source.content_hash, and base doc.md hash."""
    base_hash = _sha256_lf(base_md)
    joined = f"{category}/{scenario}\n{source_content_hash}\n{base_hash}\n"
    return "sha256:" + hashlib.sha256(joined.encode("utf-8")).hexdigest()


def compute_extraction_output_hash(md_text: str) -> str | None:
    """Compute SHA-256 of standalone extraction.md."""
    if md_text.strip():
        return _sha256_lf(md_text)
    return None


def _workspace_root_for_doc_dir(doc_dir: Any) -> Any:
    """Derive the workspace root from <root>/docs/<cat>/<scn>/<doc_id> or legacy <root>/kb/docs/..."""
    from kb_cli.core.paths import workspace_root_for_doc_dir

    return workspace_root_for_doc_dir(doc_dir)


def _resolve_ref_dir(
    root: Path,
    ref_id: str,
    *,
    index_conn: Any = None,
    doc_dir_map: dict[str, Path] | None = None,
) -> Path | None:
    if doc_dir_map is not None and ref_id in doc_dir_map:
        return doc_dir_map[ref_id]
    if index_conn is not None:
        try:
            from sqlalchemy import select
            from kb_cli.core.models.index import DocsMeta

            rel = index_conn.execute(select(DocsMeta.path).where(DocsMeta.doc_id == ref_id)).scalar_one_or_none()
            if rel:
                return root / str(rel)
        except Exception:
            pass
    from kb_cli.core.doc_utils import find_doc_dir

    return find_doc_dir(root, ref_id)


def applied_references_stale(
    meta: dict[str, Any],
    doc_dir: Any,
    *,
    index_conn: Any = None,
    doc_dir_map: dict[str, Path] | None = None,
) -> bool:
    """Return True when a recorded cited reference is missing, deprecated, or its base_fingerprint changed."""
    last = (meta.get("extraction") or {}).get("last_applied")
    if not isinstance(last, dict) or doc_dir is None:
        return False
    references = last.get("references")
    if not isinstance(references, list) or not references:
        return False
    root = _workspace_root_for_doc_dir(doc_dir)
    if root is None:
        return False

    for ref in references:
        if not isinstance(ref, dict):
            continue
        ref_id = str(ref.get("doc_id") or "")
        if not ref_id:
            continue
        expected = str(ref.get("base_fingerprint") or "")
        if not expected:
            return True
        rdir = _resolve_ref_dir(root, ref_id, index_conn=index_conn, doc_dir_map=doc_dir_map)
        if rdir is None:
            return True
        meta_path = rdir / "doc.meta.json"
        md_path = rdir / "doc.md"
        if not meta_path.is_file() or not md_path.is_file():
            return True
        try:
            rmeta = json.loads(meta_path.read_text(encoding="utf-8"))
            rmd = md_path.read_text(encoding="utf-8")
        except Exception:
            return True
        if str((rmeta.get("governance") or {}).get("status") or "") == "deprecated":
            return True
        current_fp = compute_base_fingerprint(
            category=str(rmeta.get("category") or ""),
            scenario=str(rmeta.get("scenario") or ""),
            source_content_hash=str((rmeta.get("source") or {}).get("content_hash") or ""),
            base_md=rmd,
        )
        if current_fp != expected:
            return True
    return False


def compute_llm_processing_state(
    meta: dict[str, Any],
    md_text: str | None = None,
    *,
    extraction_md: str | None = None,
    doc_dir: Any = None,
    index_conn: Any = None,
    doc_dir_map: dict[str, Path] | None = None,
) -> str:
    """Derive not_processed | current | stale from doc.meta.json, doc.md, and extraction.md."""
    enh = meta.get("extraction")
    if not isinstance(enh, dict):
        return "not_processed"
    last = enh.get("last_applied")
    if not isinstance(last, dict):
        return "not_processed"

    if md_text is None and doc_dir is not None:
        md_path = doc_dir / "doc.md"
        if md_path.is_file():
            md_text = md_path.read_text(encoding="utf-8")
    if extraction_md is None and doc_dir is not None:
        ext_path = doc_dir / "extraction.md"
        if ext_path.is_file():
            extraction_md = ext_path.read_text(encoding="utf-8")

    if md_text is None or not last.get("base_fingerprint") or not last.get("output_hash"):
        return "stale"

    cur_fp = compute_base_fingerprint(
        category=str(meta.get("category") or ""),
        scenario=str(meta.get("scenario") or ""),
        source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
        base_md=md_text,
    )
    cur_out = _sha256_lf(extraction_md) if extraction_md is not None else None
    if cur_out is not None and cur_fp == last.get("base_fingerprint") and cur_out == last.get("output_hash"):
        return (
            "stale"
            if applied_references_stale(meta, doc_dir, index_conn=index_conn, doc_dir_map=doc_dir_map)
            else "current"
        )
    return "stale"


def is_extraction_current_for_profile(
    meta: dict[str, Any],
    md_text: str,
    *,
    doc_dir: Path,
    profile_id: str,
    profile_version: str,
) -> bool:
    """Check both evidence freshness and the requested extraction configuration."""
    last = (meta.get("extraction") or {}).get("last_applied")
    return (
        isinstance(last, dict)
        and last.get("profile_id") == profile_id
        and last.get("profile_version") == profile_version
        and compute_llm_processing_state(meta, md_text, doc_dir=doc_dir) == "current"
    )
