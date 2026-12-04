"""Document extraction state machine, base_fingerprint, and section boundary helpers."""

from __future__ import annotations

import hashlib
from typing import Any

ENH_START = "<!-- kb-cli:extraction:start -->"
ENH_END = "<!-- kb-cli:extraction:end -->"


def _norm_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def _sha256_lf(text: str) -> str:
    return "sha256:" + hashlib.sha256(_norm_lf(text).encode("utf-8")).hexdigest()


def strip_extraction_section(md_text: str) -> tuple[str, str | None]:
    """Return (base_md_without_extraction, extraction_block_with_markers_or_None)."""
    s_idx = md_text.find(ENH_START)
    e_idx = md_text.find(ENH_END)
    if s_idx != -1 and e_idx != -1 and e_idx > s_idx:
        end_pos = e_idx + len(ENH_END)
        enh_block = md_text[s_idx:end_pos]
        before = md_text[:s_idx].rstrip()
        after = md_text[end_pos:].lstrip()
        base = f"{before}\n{after}".rstrip() + "\n" if after else (before + "\n" if before else "")
        return base, enh_block
    return md_text, None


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
    """Compute SHA-256 of standalone extraction.md or inline extraction section."""
    _, enh_block = strip_extraction_section(md_text)
    if enh_block is not None:
        return _sha256_lf(enh_block)
    if md_text.strip():
        return _sha256_lf(md_text)
    return None


def _workspace_root_for_doc_dir(doc_dir: Any) -> Any:
    """Derive the workspace root from <root>/kb/docs/<cat>/<scn>/<doc_id>."""
    parents = getattr(doc_dir, "parents", None)
    if parents is None or len(parents) < 5:
        return None
    return parents[4]


def applied_references_stale(meta: dict[str, Any], doc_dir: Any) -> bool:
    """Return True when a recorded reference is missing, deprecated, or its base changed."""
    last = (meta.get("extraction") or {}).get("last_applied")
    if not isinstance(last, dict):
        return False
    references = last.get("references")
    if not isinstance(references, list) or not references or doc_dir is None:
        return False
    root = _workspace_root_for_doc_dir(doc_dir)
    if root is None:
        return False
    from kb_cli.core.extraction.references import reference_dependency_problems

    return bool(reference_dependency_problems(root, references))


def compute_llm_processing_state(
    meta: dict[str, Any],
    md_text: str | None = None,
    *,
    extraction_md: str | None = None,
    doc_dir: Any = None,
) -> str:
    """Derive not_processed | current | stale from doc.meta.json, doc.md, and extraction.md."""
    enh = meta.get("extraction")
    if not isinstance(enh, dict):
        return "not_processed"
    last = enh.get("last_applied")
    if not isinstance(last, dict):
        return "not_processed"

    if extraction_md is None and doc_dir is not None:
        ext_path = doc_dir / "extraction.md"
        if ext_path.is_file():
            extraction_md = ext_path.read_text(encoding="utf-8")

    if md_text is not None and last.get("base_fingerprint") and last.get("output_hash"):
        base_md, inline_block = strip_extraction_section(md_text)
        cur_fp = compute_base_fingerprint(
            category=str(meta.get("category") or ""),
            scenario=str(meta.get("scenario") or ""),
            source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
            base_md=base_md,
        )
        if extraction_md is not None:
            cur_out = _sha256_lf(extraction_md)
        elif inline_block is not None:
            cur_out = _sha256_lf(inline_block)
        else:
            cur_out = None
        if cur_out is not None and cur_fp == last.get("base_fingerprint") and cur_out == last.get("output_hash"):
            return "stale" if applied_references_stale(meta, doc_dir) else "current"
        return "stale"

    # Fallback when md_text is not supplied
    base_hash = last.get("base_content_hash")
    cur_hash = (meta.get("source") or {}).get("content_hash")
    if base_hash and cur_hash and base_hash == cur_hash:
        return "stale" if applied_references_stale(meta, doc_dir) else "current"
    base_rev = last.get("base_revision")
    cur_rev = (meta.get("governance") or {}).get("revision")
    if not base_hash and base_rev is not None and cur_rev is not None and int(base_rev) == int(cur_rev):
        return "stale" if applied_references_stale(meta, doc_dir) else "current"
    return "stale"
