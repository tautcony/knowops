"""Document extraction state machine, base_fingerprint, and section boundary helpers."""

from __future__ import annotations

import hashlib
from pathlib import Path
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


def _related_doc_ids_for_stale(meta: dict[str, Any]) -> list[str]:
    """Return doc ids of *confirmed* outgoing relations (draft suggestions must not skew state)."""
    doc_id = str(meta.get("doc_id") or "")
    related: set[str] = set()
    for rel in meta.get("relations") or []:
        if not isinstance(rel, dict) or not rel.get("target_doc_id"):
            continue
        if str(rel.get("status") or "confirmed") != "confirmed":
            continue
        related.add(str(rel["target_doc_id"]))
    related.discard(doc_id)
    return sorted(related)


def _load_relation_context(
    root: Any, doc_id: str, known_ids: set[str]
) -> tuple[list[str], dict[str, Any]]:
    """Return (reverse-related confirmed ids, doc_id -> doc_dir) using one index connection.

    Path lookups come from `docs_meta` instead of a per-doc `find_doc_dir` glob, which keeps
    full-index state computation from degrading into O(N^2) directory scans.
    """
    related: list[str] = []
    dirs: dict[str, Any] = {}
    if not doc_id:
        return related, dirs

    from kb_cli.core.db import index_db_file
    import sqlite3

    db_path = index_db_file(root)
    if not db_path.is_file():
        return related, dirs
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            conn.execute("PRAGMA busy_timeout=2000")
            related = [
                str(row[0])
                for row in conn.execute(
                    """
                    SELECT substr(source_node_id, 5)
                    FROM graph_edges
                    WHERE target_node_id = ?
                      AND effective_state = 'active'
                      AND origins_json LIKE '%"metadata"%'
                      AND source_node_id LIKE 'doc:%'
                    """,
                    (f"doc:{doc_id}",),
                ).fetchall()
            ]
            ids = sorted({str(i) for i in known_ids if i} | set(related))
            if ids:
                placeholders = ",".join("?" for _ in ids)
                for row in conn.execute(
                    f"SELECT doc_id, path FROM docs_meta WHERE doc_id IN ({placeholders})",
                    ids,
                ).fetchall():
                    dirs[str(row[0])] = root / str(row[1])
        finally:
            conn.close()
    except Exception:
        pass
    return related, dirs


def applied_references_stale(meta: dict[str, Any], doc_dir: Any) -> bool:
    """Return True when a recorded reference is missing, deprecated, its base changed, or a primary extraction updated."""
    last = (meta.get("extraction") or {}).get("last_applied")
    if not isinstance(last, dict) or doc_dir is None:
        return False
    root = _workspace_root_for_doc_dir(doc_dir)
    if root is None:
        return False

    references = last.get("references")
    cited_map: dict[str, dict[str, Any]] = {}
    if isinstance(references, list) and references:
        from kb_cli.core.extraction.references import reference_dependency_problems

        if reference_dependency_problems(root, references):
            return True
        for ref in references:
            if isinstance(ref, dict) and ref.get("doc_id"):
                cited_map[str(ref["doc_id"])] = ref

    # Propagation from primary extractions (cascade_depth == 0) of related docs.
    # Cascade refreshes (cascade_depth >= 1) never propagate further, preventing ping-pong loops.
    from kb_cli.core.doc_utils import find_doc_dir
    import json

    self_applied_at = str(last.get("applied_at") or "")
    doc_id = str(meta.get("doc_id") or "")
    meta_related = _related_doc_ids_for_stale(meta)
    reverse_ids, dir_map = _load_relation_context(root, doc_id, set(cited_map.keys()) | set(meta_related))
    related_ids = set(reverse_ids) | set(meta_related)
    candidate_ids = sorted(set(cited_map) | related_ids)
    for ref_id in candidate_ids:
        rdir = dir_map.get(ref_id)
        if rdir is None:
            # Index may lag behind freshly committed docs; fall back to a direct lookup.
            rdir = find_doc_dir(root, ref_id)
        if rdir is None or not (rdir / "doc.meta.json").is_file():
            continue
        try:
            rmeta = json.loads((rdir / "doc.meta.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        rlast = (rmeta.get("extraction") or {}).get("last_applied")
        if not isinstance(rlast, dict) or not rlast.get("output_hash"):
            continue
        if int(rlast.get("cascade_depth", 0) or 0) >= 1:
            continue
        cited_entry = cited_map.get(ref_id)
        if cited_entry is not None and "extraction_output_hash" in cited_entry and (
            cited_entry["extraction_output_hash"] is not None or ref_id in related_ids
        ):
            if rlast.get("output_hash") != cited_entry.get("extraction_output_hash"):
                return True
        elif ref_id in related_ids and self_applied_at and str(rlast.get("applied_at") or "") > self_applied_at:
            return True
    return False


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
        and (last.get("profile_id") or last.get("profile")) == profile_id
        and last.get("profile_version") == profile_version
        and compute_llm_processing_state(meta, md_text, doc_dir=doc_dir) == "current"
    )
