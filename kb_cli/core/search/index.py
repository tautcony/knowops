"""Transactional SQLite index (7 tables), catalog.json export, and repo-scoped AST rebuild."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from kb_cli.core.config import load_config, load_taxonomy, resolve_index_db_url
from kb_cli.core.pipeline.meta import strip_deprecated_meta_fields
from kb_cli.core.db import (
    chunked,
    index_db_file,
    insert_ignore_rows,
    open_session,
    prepare_index_db,
    upsert_rows,
)
from kb_cli.core.models.index import (
    CodeEdge,
    CodeSymbol,
    DocEntity,
    DocReferenceDep,
    DocsMeta,
    DocTag,
    IndexMeta,
    SymbolTag,
)
from kb_cli.core.doc_utils import (
    find_doc_dir,
    read_source_code_for_meta,
    resolve_parser_name,
    staging_dir,
    utc_now_iso,
)
from kb_cli.core.extraction.state import (
    compute_base_fingerprint,
    compute_llm_processing_state,
)
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.search.markdown_links import (
    markdown_link_locations,
    markdown_link_targets,
    source_file_path,
)
from kb_cli.core.search.knowledge_graph import migrate_legacy_edge_reviews, project_graph_in_tx
from kb_cli.core.tags import dedupe, effective_tags, normalize_tag, tag_namespace
from kb_cli.parsers import ensure_builtin_parsers_registered
from kb_cli.parsers.base import require_parser
from kb_cli.parsers.models import ParserContext


def index_db_path(root: Path) -> Path:
    return index_db_file(root)


def catalog_json_path(root: Path) -> Path:
    from kb_cli.core.paths import catalog_path

    return catalog_path(root)


def get_generation_id(root: Path) -> int | None:
    url = resolve_index_db_url(root)
    if url.startswith("sqlite:") and ":memory:" not in url:
        db_path = index_db_path(root)
        if not db_path.is_file():
            return None
    try:
        session = open_session(url, read_only=True)
        try:
            val = session.execute(
                select(IndexMeta.value).where(IndexMeta.key == "generation_id")
            ).scalar_one_or_none()
            return int(val) if val is not None else None
        finally:
            session.close()
    except Exception:
        return None


def _classify_entity_kind(entity: str) -> str:
    if re.match(r"^[A-Z]{2,6}[-_][A-Z0-9_-]{2,}$", entity):
        return "error_code"
    if "." in entity and entity.replace(".", "").replace("_", "").isalnum():
        return "table"
    if entity.isupper() and "_" in entity:
        return "config_key"
    return "other"


def _compute_llm_processing_state(
    meta: dict[str, Any],
    md_text: str | None = None,
    doc_dir: Path | None = None,
    *,
    index_conn: Any = None,
) -> str:
    return compute_llm_processing_state(meta, md_text, doc_dir=doc_dir, index_conn=index_conn)


@dataclass(frozen=True, slots=True)
class _PreparedDocPayload:
    ddir: Path
    meta: dict[str, Any]
    md_text: str | None
    meta_row: dict[str, Any]
    ref_rows: list[dict[str, Any]]
    tag_rows: list[dict[str, Any]]
    entity_rows: list[dict[str, Any]]
    link_locs: list[dict[str, int | str]]


def _prepare_doc_payload(
    ddir: Path,
    *,
    meta: dict[str, Any] | None,
    taxonomy: dict[str, Any] | None,
    ast_tags: list[str] | None,
) -> _PreparedDocPayload:
    resolved_meta: dict[str, Any] = (
        json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8")) if meta is None else meta
    )
    from kb_cli.core.paths import workspace_root_for_doc_dir

    did = resolved_meta["doc_id"]
    ws_root = workspace_root_for_doc_dir(ddir)
    rel_doc_path = ddir.relative_to(ws_root).as_posix() if ws_root is not None else ddir.as_posix()

    effective = effective_tags(resolved_meta, taxonomy, ast_tags=ast_tags)
    merged_tags = [item["tag"] for item in effective]
    curated = resolved_meta.get("curated") or {}
    entities = list(resolved_meta.get("entities") or [])
    gov = resolved_meta.get("governance") or {}
    src = resolved_meta.get("source") or {}
    md_path = ddir / "doc.md"
    md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
    base_fingerprint = (
        compute_base_fingerprint(
            category=str(resolved_meta.get("category") or ""),
            scenario=str(resolved_meta.get("scenario") or ""),
            source_content_hash=str(src.get("content_hash") or ""),
            base_md=md_text,
        )
        if md_text is not None
        else None
    )
    file_path = source_file_path(src)
    link_locs = markdown_link_locations(md_text or "", file_path)
    link_targets = sorted({str(loc["target"]) for loc in link_locs})

    meta_row = {
        "doc_id": did,
        "path": rel_doc_path,
        "title": resolved_meta["title"],
        "category": resolved_meta["category"],
        "scenario": resolved_meta["scenario"],
        "summary": resolved_meta["summary"],
        "tags_json": json.dumps(merged_tags, ensure_ascii=False),
        "entities_json": json.dumps(entities, ensure_ascii=False),
        "owner": gov.get("owner"),
        "status": gov.get("status", "draft"),
        "revision": int(gov.get("revision", 1)),
        "update_state": gov.get("update_state", "synced"),
        "source_id": src["source_id"],
        "source_type": src["source_type"],
        "source_key": src["source_key"],
        "content_hash": src["content_hash"],
        "curated_notes": curated.get("notes"),
        "llm_processing_state": "none",
        "base_fingerprint": base_fingerprint,
        "source_file_path": file_path,
        "markdown_links_json": json.dumps(link_targets, ensure_ascii=False),
        "updated_at": src.get("ingested_at") or utc_now_iso(),
    }
    ref_rows = []
    for reference in ((resolved_meta.get("extraction") or {}).get("last_applied") or {}).get("references") or []:
        if not isinstance(reference, dict):
            continue
        ref_doc_id = str(reference.get("doc_id") or "")
        if not ref_doc_id:
            continue
        ref_rows.append(
            {
                "dependent_doc_id": did,
                "reference_doc_id": ref_doc_id,
                "base_fingerprint": str(reference.get("base_fingerprint") or ""),
            }
        )
    tag_rows = [
        {
            "doc_id": did,
            "tag": item["tag"],
            "tag_lower": item["tag"].lower(),
            "namespace": item["namespace"],
            "origin": item["origin"],
            "confidence": item["confidence"],
        }
        for item in effective
    ]
    entity_rows = [
        {
            "doc_id": did,
            "entity": ent,
            "entity_lower": ent.lower(),
            "entity_kind": _classify_entity_kind(ent),
        }
        for ent in entities
    ]
    return _PreparedDocPayload(
        ddir=ddir,
        meta=resolved_meta,
        md_text=md_text,
        meta_row=meta_row,
        ref_rows=ref_rows,
        tag_rows=tag_rows,
        entity_rows=entity_rows,
        link_locs=link_locs,
    )


def _upsert_docs_batch_in_tx(
    session: Session,
    doc_dirs: list[Path],
    *,
    taxonomy: dict[str, Any] | None,
    ast_tags_by_doc: dict[str, list[str]],
    doc_metas: dict[str, dict[str, Any]] | None = None,
    max_workers: int = 1,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[dict[str, list[dict[str, int | str]]], dict[str, str]]:
    total = len(doc_dirs)
    if total == 0:
        return {}, {}

    def _one(ddir: Path):
        did = ddir.name
        return _prepare_doc_payload(
            ddir,
            meta=(doc_metas.get(did) if doc_metas is not None else None),
            taxonomy=taxonomy,
            ast_tags=ast_tags_by_doc.get(did),
        )

    if max_workers > 1 and total > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, total)) as pool:
            prepared = list(pool.map(_one, doc_dirs))
    else:
        prepared = [_one(ddir) for ddir in doc_dirs]

    all_doc_ids: list[str] = []
    all_meta_rows: list[dict[str, Any]] = []
    all_ref_rows: list[dict[str, Any]] = []
    all_tag_rows: list[dict[str, Any]] = []
    all_entity_rows: list[dict[str, Any]] = []
    precomputed_md_links: dict[str, list[dict[str, int | str]]] = {}
    precomputed_bodies: dict[str, str] = {}

    for idx, item in enumerate(prepared, start=1):
        did = item.meta_row["doc_id"]
        item.meta_row["llm_processing_state"] = _compute_llm_processing_state(
            item.meta, item.md_text, doc_dir=item.ddir, index_conn=session
        )
        all_doc_ids.append(did)
        all_meta_rows.append(item.meta_row)
        all_ref_rows.extend(item.ref_rows)
        all_tag_rows.extend(item.tag_rows)
        all_entity_rows.extend(item.entity_rows)
        if item.meta_row["status"] != "deprecated":
            precomputed_md_links[did] = item.link_locs
            if item.md_text is not None:
                precomputed_bodies[did] = item.md_text
        if on_progress is not None and (idx % 100 == 0 or idx == total):
            on_progress(f"Indexing documents: {idx}/{total} doc(s)")

    for batch in chunked(all_doc_ids):
        session.execute(delete(DocReferenceDep).where(DocReferenceDep.dependent_doc_id.in_(batch)))
        session.execute(delete(DocTag).where(DocTag.doc_id.in_(batch)))
        session.execute(delete(DocEntity).where(DocEntity.doc_id.in_(batch)))

    upsert_rows(session, DocsMeta, all_meta_rows, conflict_cols=["doc_id"])
    upsert_rows(session, DocReferenceDep, all_ref_rows, conflict_cols=["dependent_doc_id", "reference_doc_id"])
    upsert_rows(session, DocTag, all_tag_rows, conflict_cols=["doc_id", "tag_lower"])
    insert_ignore_rows(session, DocEntity, all_entity_rows, conflict_cols=["doc_id", "entity"])
    return precomputed_md_links, precomputed_bodies


def _upsert_doc_in_tx(
    session: Session,
    ddir: Path,
    *,
    taxonomy: dict[str, Any] | None = None,
    ast_tags: list[str] | None = None,
) -> None:
    from kb_cli.core.paths import workspace_root_for_doc_dir

    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    did = meta["doc_id"]
    ws_root = workspace_root_for_doc_dir(ddir)
    rel_doc_path = ddir.relative_to(ws_root).as_posix() if ws_root is not None else ddir.as_posix()

    effective = effective_tags(meta, taxonomy, ast_tags=ast_tags)
    merged_tags = [item["tag"] for item in effective]
    curated = meta.get("curated") or {}
    entities = list(meta.get("entities") or [])
    gov = meta.get("governance") or {}
    src = meta.get("source") or {}
    md_path = ddir / "doc.md"
    md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
    llm_state = _compute_llm_processing_state(meta, md_text, doc_dir=ddir, index_conn=session)
    base_md = md_text
    base_fingerprint = (
        compute_base_fingerprint(
            category=str(meta.get("category") or ""),
            scenario=str(meta.get("scenario") or ""),
            source_content_hash=str(src.get("content_hash") or ""),
            base_md=base_md,
        )
        if base_md is not None
        else None
    )
    file_path = source_file_path(src)
    link_targets = markdown_link_targets(base_md or "", file_path)

    upsert_rows(
        session,
        DocsMeta,
        [
            {
                "doc_id": did,
                "path": rel_doc_path,
                "title": meta["title"],
                "category": meta["category"],
                "scenario": meta["scenario"],
                "summary": meta["summary"],
                "tags_json": json.dumps(merged_tags, ensure_ascii=False),
                "entities_json": json.dumps(entities, ensure_ascii=False),
                "owner": gov.get("owner"),
                "status": gov.get("status", "draft"),
                "revision": int(gov.get("revision", 1)),
                "update_state": gov.get("update_state", "synced"),
                "source_id": src["source_id"],
                "source_type": src["source_type"],
                "source_key": src["source_key"],
                "content_hash": src["content_hash"],
                "curated_notes": curated.get("notes"),
                "llm_processing_state": llm_state,
                "base_fingerprint": base_fingerprint,
                "source_file_path": file_path,
                "markdown_links_json": json.dumps(link_targets, ensure_ascii=False),
                "updated_at": src.get("ingested_at") or utc_now_iso(),
            }
        ],
        conflict_cols=["doc_id"],
    )

    session.execute(delete(DocReferenceDep).where(DocReferenceDep.dependent_doc_id == did))
    ref_rows = []
    for reference in ((meta.get("extraction") or {}).get("last_applied") or {}).get("references") or []:
        if not isinstance(reference, dict):
            continue
        ref_doc_id = str(reference.get("doc_id") or "")
        if not ref_doc_id:
            continue
        ref_rows.append(
            {
                "dependent_doc_id": did,
                "reference_doc_id": ref_doc_id,
                "base_fingerprint": str(reference.get("base_fingerprint") or ""),
            }
        )
    upsert_rows(session, DocReferenceDep, ref_rows, conflict_cols=["dependent_doc_id", "reference_doc_id"])

    session.execute(delete(DocTag).where(DocTag.doc_id == did))
    tag_rows = [
        {
            "doc_id": did,
            "tag": item["tag"],
            "tag_lower": item["tag"].lower(),
            "namespace": item["namespace"],
            "origin": item["origin"],
            "confidence": item["confidence"],
        }
        for item in effective
    ]
    upsert_rows(session, DocTag, tag_rows, conflict_cols=["doc_id", "tag_lower"])

    session.execute(delete(DocEntity).where(DocEntity.doc_id == did))
    entity_rows = [
        {
            "doc_id": did,
            "entity": ent,
            "entity_lower": ent.lower(),
            "entity_kind": _classify_entity_kind(ent),
        }
        for ent in entities
    ]
    insert_ignore_rows(session, DocEntity, entity_rows, conflict_cols=["doc_id", "entity"])


def _extract_code_from_doc_or_staging(root: Path, ddir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Load AST symbols/edges from staging or by re-parsing raw source / doc.md."""
    did = ddir.name
    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    src = meta.get("source") or {}
    git_info = src.get("git") or {}
    sfile = staging_dir(root, did) / "ingested.json"
    if sfile.is_file():
        payload = json.loads(sfile.read_text(encoding="utf-8"))
        if (
            all(payload.get(key) == src.get(key) for key in ("source_key", "content_hash", "pipeline_version"))
            and payload.get("commit_sha") == git_info.get("commit_sha")
        ):
            pr = payload.get("parse_result") or {}
            return pr.get("symbols") or [], pr.get("edges") or [], payload["source_id"]

    repo_id = src.get("source_id", "unknown")
    if meta.get("category") != "code":
        return [], [], repo_id

    commit_sha = git_info.get("commit_sha") or "local"
    file_path = git_info.get("file_path") or Path(src.get("raw_path", did)).name
    code_text, _origin = read_source_code_for_meta(root, meta)
    if code_text is None:
        # Fallback: extract fenced code block from doc.md
        md_text = (ddir / "doc.md").read_text(encoding="utf-8")
        m = re.search(r"```[a-zA-Z0-9_-]*\n([\s\S]*?)\n```", md_text)
        code_text = m.group(1) if m else md_text

    taxonomy = load_taxonomy(root)
    parser_name = resolve_parser_name(taxonomy, meta.get("category", ""), meta.get("scenario", ""), file_path)
    ensure_builtin_parsers_registered()
    parser = require_parser(parser_name)
    units = parser.parse_source_text(
        code_text,
        ParserContext(
            root=root,
            doc_id=did,
            source_id=repo_id,
            source_type=str(src.get("source_type") or "local_dir"),
            source_key=str(src.get("source_key") or ""),
            rel_path=file_path,
            category=meta["category"],
            scenario=meta["scenario"],
            commit_sha=commit_sha,
        ),
    )
    source_section = src.get("source_section")
    matching = (unit for unit in units if (unit.source_section or unit.sub_key) == source_section)
    unit = units[0] if len(units) == 1 else next(matching, None)
    if unit is None:
        return [], [], repo_id
    return [asdict(s) for s in unit.symbols], [asdict(e) for e in unit.edges], repo_id


_RESOLVABLE_EDGE_TYPES = ("calls", "imports", "extends", "implements", "reads_table", "writes_table")


@dataclass
class SymbolLookup:
    """Global cross-repo/cross-language symbol lookup tables with O(1) suffix indexes."""

    by_qname: dict[str, str]
    by_name: dict[str, list[str]]
    by_dot_suffix: dict[str, str] = field(default_factory=dict)
    by_slash_suffix: dict[str, str] = field(default_factory=dict)
    memo: dict[tuple[str, str], tuple[str | None, str]] = field(default_factory=dict)


def _index_suffixes(table: dict[str, str], upper_qname: str, sep: str, sym_id: str) -> None:
    idx = upper_qname.find(sep)
    while idx != -1:
        suf = upper_qname[idx + 1 :]
        if suf:
            table.setdefault(suf, sym_id)
        idx = upper_qname.find(sep, idx + 1)


def _build_symbol_lookup(session: Session) -> SymbolLookup:
    """Build global cross-repo/cross-language symbol lookup tables from code_symbols."""
    by_qname: dict[str, str] = {}
    by_name: dict[str, list[str]] = {}
    by_dot_suffix: dict[str, str] = {}
    by_slash_suffix: dict[str, str] = {}
    rows = session.execute(select(CodeSymbol.symbol_id, CodeSymbol.name, CodeSymbol.qualified_name)).all()
    for sym_id, name, qname in rows:
        uq = qname.upper()
        by_qname[qname] = sym_id
        by_qname[uq] = sym_id
        by_name.setdefault(name, []).append(sym_id)
        by_name.setdefault(name.upper(), []).append(sym_id)
        if "." in uq:
            _index_suffixes(by_dot_suffix, uq, ".", sym_id)
        if "/" in uq:
            _index_suffixes(by_slash_suffix, uq, "/", sym_id)
    return SymbolLookup(
        by_qname=by_qname,
        by_name=by_name,
        by_dot_suffix=by_dot_suffix,
        by_slash_suffix=by_slash_suffix,
    )


def _resolve_edge_target(
    tname: str,
    edge_type: str,
    lookup: SymbolLookup,
) -> tuple[str | None, str]:
    """Resolve target_symbol_id and resolution_status across languages and repositories."""
    if edge_type not in _RESOLVABLE_EDGE_TYPES:
        return None, "unresolved"

    cache_key = (tname, edge_type)
    cached = lookup.memo.get(cache_key)
    if cached is not None:
        return cached

    res = _resolve_edge_target_uncached(tname, edge_type, lookup)
    lookup.memo[cache_key] = res
    return res


def _resolve_edge_target_uncached(
    tname: str,
    edge_type: str,
    lookup: SymbolLookup,
) -> tuple[str | None, str]:
    if edge_type == "imports":
        top_pkg = tname.split(".", 1)[0].strip()
        if top_pkg in sys.stdlib_module_names or tname.startswith("node:"):
            return None, "external"

    by_qname = lookup.by_qname
    by_name = lookup.by_name
    norm_path = tname.lstrip("./")
    upper_tname = tname.upper()
    upper_norm = norm_path.upper()
    for cand in (tname, upper_tname, norm_path, upper_norm):
        if cand in by_qname:
            return by_qname[cand], "resolved"

    # Suffix match for qualified names (e.g. Target.ping -> p.Target.ping, kb_cli.core.config <-> core.config)
    if upper_tname and upper_tname in lookup.by_dot_suffix:
        return lookup.by_dot_suffix[upper_tname], "resolved"
    if upper_norm and upper_norm in lookup.by_slash_suffix:
        return lookup.by_slash_suffix[upper_norm], "resolved"

    if edge_type == "imports" and "." in upper_tname:
        idx = upper_tname.find(".")
        while idx != -1:
            sub = upper_tname[idx + 1 :]
            if sub in by_qname:
                return by_qname[sub], "resolved"
            idx = upper_tname.find(".", idx + 1)

    short_name = norm_path.rsplit("/", 1)[-1] if "/" in norm_path else tname.split(".")[-1]
    candidates = by_name.get(short_name) or by_name.get(short_name.upper()) or []
    if candidates:
        return candidates[0], "resolved"

    if edge_type == "imports" and (tname.startswith(".") or "/" in tname):
        for ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".vue", "/index.ts", "/index.js"):
            ext_upper = f"{upper_norm}{ext.upper()}"
            if ext_upper in by_qname:
                return by_qname[ext_upper], "resolved"
            if ext_upper in lookup.by_slash_suffix:
                return lookup.by_slash_suffix[ext_upper], "resolved"
            ext_short = f"{short_name}{ext}".upper()
            ext_cands = by_name.get(ext_short) or []
            if ext_cands:
                return ext_cands[0], "resolved"

    return None, "unresolved"


def _insert_symbols_in_tx(session: Session, symbols: list[dict[str, Any]]) -> None:
    rows = [
        {
            "symbol_id": sym["symbol_id"],
            "doc_id": sym.get("doc_id"),
            "repo_id": sym["repo_id"],
            "commit_sha": sym["commit_sha"],
            "file_path": sym["file_path"],
            "lang": sym["lang"],
            "kind": sym["kind"],
            "name": sym["name"],
            "qualified_name": sym["qualified_name"],
            "signature": sym.get("signature"),
            "start_line": int(sym["start_line"]),
            "end_line": int(sym["end_line"]),
        }
        for sym in symbols
    ]
    upsert_rows(session, CodeSymbol, rows, conflict_cols=["symbol_id"])


def _insert_edges_in_tx(
    session: Session,
    edges: list[dict[str, Any]],
    lookup: SymbolLookup,
) -> None:
    rows: list[dict[str, Any]] = []
    for edge in edges:
        target_sym_id = edge.get("target_symbol_id")
        res_status = edge.get("resolution_status", "unresolved")
        tname = edge["target_name"]
        if edge["edge_type"] in _RESOLVABLE_EDGE_TYPES and not target_sym_id:
            target_sym_id, res_status = _resolve_edge_target(tname, edge["edge_type"], lookup)
        rows.append(
            {
                "source_symbol_id": edge["source_symbol_id"],
                "edge_type": edge["edge_type"],
                "target_symbol_id": target_sym_id,
                "target_name": tname,
                "resolution_status": res_status,
                "commit_sha": edge["commit_sha"],
                "file_path": edge["file_path"],
                "line_no": int(edge["line_no"]),
                "col_no": int(edge.get("col_no", 0)),
            }
        )
    upsert_rows(
        session,
        CodeEdge,
        rows,
        conflict_cols=["source_symbol_id", "edge_type", "target_name", "line_no", "col_no"],
    )


def _delete_doc_from_meta_in_tx(session: Session, did: str) -> None:
    session.execute(delete(DocEntity).where(DocEntity.doc_id == did))
    session.execute(delete(DocTag).where(DocTag.doc_id == did))
    session.execute(delete(DocReferenceDep).where(DocReferenceDep.dependent_doc_id == did))
    sym_ids = session.execute(select(CodeSymbol.symbol_id).where(CodeSymbol.doc_id == did)).scalars().all()
    for batch in chunked(sym_ids):
        session.execute(delete(SymbolTag).where(SymbolTag.symbol_id.in_(batch)))
    session.execute(delete(DocsMeta).where(DocsMeta.doc_id == did))


_EDGE_SYMBOL_TAGS: dict[str, tuple[str, ...]] = {
    "uses_config": ("role:ops", "ops:config"),
    "reads_table": ("req:data_model",),
    "writes_table": ("req:data_model",),
}


def _derive_symbol_tags(
    symbols: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    taxonomy: dict[str, Any] | None,
) -> dict[str, list[str]]:
    """Derive symbol-level tags from symbol kind, parser hints, and AST edges."""
    per_symbol: dict[str, list[str]] = {}

    def _add(symbol_id: str, tags: Any) -> None:
        bucket = per_symbol.setdefault(symbol_id, [])
        for tag in tags or []:
            norm = normalize_tag(str(tag), taxonomy)
            if norm and norm not in bucket:
                bucket.append(norm)

    for sym in symbols:
        sid = sym["symbol_id"]
        if sym.get("kind") == "table":
            _add(sid, ["req:data_model"])
        hints = sym.get("hints") or {}
        if isinstance(hints, dict):
            _add(sid, hints.get("tags") or [])

    for edge in edges:
        mapped = _EDGE_SYMBOL_TAGS.get(str(edge.get("edge_type")))
        if mapped:
            _add(edge["source_symbol_id"], mapped)

    return per_symbol


def _replace_symbol_tags_in_tx(
    session: Session,
    symbols: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    taxonomy: dict[str, Any] | None,
) -> dict[str, list[str]]:
    """Rewrite symbol_tags for the given symbols and return aggregated doc-level ast tags."""
    per_symbol = _derive_symbol_tags(symbols, edges, taxonomy)
    doc_tags: dict[str, list[str]] = {}
    sids = [sym["symbol_id"] for sym in symbols]
    for batch in chunked(sids):
        session.execute(delete(SymbolTag).where(SymbolTag.symbol_id.in_(batch)))
    tag_rows: list[dict[str, Any]] = []
    for sym in symbols:
        sid = sym["symbol_id"]
        for tag in per_symbol.get(sid, []):
            tag_rows.append(
                {
                    "symbol_id": sid,
                    "tag": tag,
                    "tag_lower": tag.lower(),
                    "namespace": tag_namespace(tag),
                    "origin": "ast",
                }
            )
            doc_id = sym.get("doc_id")
            if doc_id:
                doc_tags.setdefault(doc_id, []).append(tag)
    upsert_rows(session, SymbolTag, tag_rows, conflict_cols=["symbol_id", "tag_lower"])
    return {did: dedupe(tags) for did, tags in doc_tags.items()}


def _symbol_tags_for_doc(session: Session, doc_id: str) -> list[str]:
    rows = session.execute(
        select(SymbolTag.tag)
        .distinct()
        .join(CodeSymbol, CodeSymbol.symbol_id == SymbolTag.symbol_id)
        .where(CodeSymbol.doc_id == doc_id)
    ).scalars().all()
    return list(rows)


def _export_catalog(session: Session, root: Path, generation_id: int) -> None:
    rows = session.execute(
        select(
            DocsMeta.doc_id,
            DocsMeta.path,
            DocsMeta.title,
            DocsMeta.category,
            DocsMeta.scenario,
            DocsMeta.summary,
            DocsMeta.tags_json,
            DocsMeta.entities_json,
            DocsMeta.owner,
            DocsMeta.status,
            DocsMeta.revision,
            DocsMeta.update_state,
            DocsMeta.source_id,
            DocsMeta.source_type,
            DocsMeta.updated_at,
        ).order_by(DocsMeta.category, DocsMeta.scenario, DocsMeta.doc_id)
    ).all()
    docs = []
    for row in rows:
        docs.append(
            {
                "doc_id": row[0],
                "path": row[1],
                "title": row[2],
                "category": row[3],
                "scenario": row[4],
                "summary": row[5],
                "tags": json.loads(row[6]),
                "entities": json.loads(row[7]),
                "owner": row[8],
                "status": row[9],
                "revision": row[10],
                "update_state": row[11],
                "source_id": row[12],
                "source_type": row[13],
                "updated_at": row[14],
            }
        )
    catalog = {
        "schema_version": "1.1",
        "generation_id": generation_id,
        "generated_at": utc_now_iso(),
        "total": len(docs),
        "docs": docs,
    }
    cat_path = catalog_json_path(root)
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cat_path.with_name("catalog.json.tmp")
    tmp.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cat_path)


def _refresh_reference_dependents(
    session: Session,
    root: Path,
    changed_doc_ids: set[str],
) -> int:
    """Recompute derived extraction state for documents citing a changed/removed reference."""
    if not changed_doc_ids:
        return 0
    changed_list = sorted(changed_doc_ids)
    dependents: list[str] = []
    for batch in chunked(changed_list):
        dependents.extend(
            str(r)
            for r in session.execute(
                select(DocReferenceDep.dependent_doc_id).where(DocReferenceDep.reference_doc_id.in_(batch))
            ).scalars().all()
        )
    refreshed = 0
    for dependent_id in sorted(set(dependents)):
        rel_path = session.execute(select(DocsMeta.path).where(DocsMeta.doc_id == dependent_id)).scalar_one_or_none()
        if not rel_path:
            continue
        ddir = root / str(rel_path)
        meta_path = ddir / "doc.meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            md_path = ddir / "doc.md"
            md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
            state = compute_llm_processing_state(meta, md_text, doc_dir=ddir, index_conn=session)
        except Exception:
            continue
        session.execute(
            update(DocsMeta).where(DocsMeta.doc_id == dependent_id).values(llm_processing_state=state)
        )
        refreshed += 1
    return refreshed


def _resolve_index_workers(root: Path, workers: int | None) -> int:
    if workers is not None:
        return max(1, int(workers))
    try:
        cfg = load_config(root)
        return max(1, int((cfg.get("pipeline") or {}).get("index_workers") or 4))
    except KBError:
        return 4


def _extract_code_for_dirs(
    root: Path,
    dirs: list[Path],
    *,
    max_workers: int,
    check_meta: bool = False,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    def _one(ddir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if check_meta:
            meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
            if meta.get("category") != "code" or (meta.get("governance") or {}).get("status") == "deprecated":
                return [], []
        syms, edgs, _ = _extract_code_from_doc_or_staging(root, ddir)
        return syms, edgs

    all_syms: list[dict[str, Any]] = []
    all_edges: list[dict[str, Any]] = []
    total = len(dirs)
    if total == 0:
        return all_syms, all_edges

    if max_workers > 1 and total > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, total)) as pool:
            for idx, (syms, edgs) in enumerate(pool.map(_one, dirs), start=1):
                all_syms.extend(syms)
                all_edges.extend(edgs)
                if on_progress is not None and (idx % 25 == 0 or idx == total):
                    on_progress(f"Extracting code symbols: {idx}/{total} doc(s)")
    else:
        for idx, ddir in enumerate(dirs, start=1):
            syms, edgs = _one(ddir)
            all_syms.extend(syms)
            all_edges.extend(edgs)
            if on_progress is not None and (idx % 25 == 0 or idx == total):
                on_progress(f"Extracting code symbols: {idx}/{total} doc(s)")
    return all_syms, all_edges


def run_index(
    root: Path,
    *,
    doc_id: str | None = None,
    rebuild: bool = False,
    workers: int | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Refresh or rebuild kb/index/index.sqlite and export matching catalog.json."""
    def _progress(msg: str) -> None:
        if on_progress is not None:
            on_progress(msg)

    index_workers = _resolve_index_workers(root, workers)

    from kb_cli.core.paths import docs_dir

    db_path = index_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    docs_root = docs_dir(root)

    # Callers own the exclusive workspace lock. Migrate before opening the
    # projection transaction so its reader sees only the selected canonical map.
    migrate_legacy_edge_reviews(root)
    if rebuild:
        strip_deprecated_meta_fields(root)

    if doc_id:
        ddir = find_doc_dir(root, doc_id)
        if not ddir:
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)
        doc_dirs = [ddir]
    else:
        doc_dirs = sorted(p.parent for p in docs_root.glob("*/*/*/doc.meta.json")) if docs_root.is_dir() else []

    session = prepare_index_db(root, rebuild=rebuild)
    review_warning: str | None = None
    try:
        gen_val = session.execute(
            select(IndexMeta.value).where(IndexMeta.key == "generation_id")
        ).scalar_one_or_none()
        new_gen = (int(gen_val) + 1) if gen_val is not None else 1

        recomputed_edges = 0
        indexed_docs_count = 0
        taxonomy = load_taxonomy(root)
        ast_tags_by_doc: dict[str, list[str]] = {}

        if rebuild:
            total_docs = len(doc_dirs)
            _progress(f"Rebuilding index for {total_docs} document(s)...")
            upsert_rows(
                session,
                IndexMeta,
                [{"key": "rebuild_state", "value": "in_progress"}],
                conflict_cols=["key"],
            )
            session.execute(delete(DocReferenceDep))
            session.execute(delete(DocEntity))
            session.execute(delete(DocTag))
            session.execute(delete(DocsMeta))
            session.execute(delete(SymbolTag))
            session.execute(delete(CodeEdge))
            session.execute(delete(CodeSymbol))

            all_syms, all_edges = _extract_code_for_dirs(
                root,
                doc_dirs,
                max_workers=index_workers,
                check_meta=True,
                on_progress=_progress,
            )

            _progress(f"Building AST edges and symbol tags ({len(all_syms)} symbol(s), {len(all_edges)} edge(s))...")
            _insert_symbols_in_tx(session, all_syms)
            lookup = _build_symbol_lookup(session)
            _insert_edges_in_tx(session, all_edges, lookup)
            recomputed_edges = len(all_edges)
            # Symbol tags must be written before doc tags so `origin='ast'` is accurate.
            ast_tags_by_doc = _replace_symbol_tags_in_tx(session, all_syms, all_edges, taxonomy)

            precomputed_md_links, precomputed_bodies = _upsert_docs_batch_in_tx(
                session,
                doc_dirs,
                taxonomy=taxonomy,
                ast_tags_by_doc=ast_tags_by_doc,
                max_workers=index_workers,
                on_progress=_progress,
            )
            indexed_docs_count = len(doc_dirs)

            # Second pass: reference freshness is judged only after every committed
            # fingerprint is known, so traversal order cannot change the exported state.
            _progress("Projecting knowledge graph and exporting catalog...")
            _refresh_reference_dependents(session, root, {ddir.name for ddir in doc_dirs})
        else:
            existing_versions = {
                row[0]: tuple(row[1:])
                for row in session.execute(
                    select(DocsMeta.doc_id, DocsMeta.content_hash, DocsMeta.status, DocsMeta.source_key)
                ).all()
            }
            existing_fingerprints = {
                row[0]: (row[1], row[2])
                for row in session.execute(
                    select(DocsMeta.doc_id, DocsMeta.base_fingerprint, DocsMeta.status)
                ).all()
            }
            disk_doc_ids = {ddir.name for ddir in doc_dirs}
            deleted_doc_ids = (
                [did for did in existing_versions if did not in disk_doc_ids] if doc_id is None else []
            )

            changed_code_dirs: list[Path] = []
            removed_code_doc_ids: set[str] = set(deleted_doc_ids)
            doc_metas: dict[str, dict[str, Any]] = {}

            for did in deleted_doc_ids:
                _delete_doc_from_meta_in_tx(session, did)

            for ddir in doc_dirs:
                did = ddir.name
                meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
                doc_metas[did] = meta
                source = meta.get("source") or {}
                cur_status = (meta.get("governance") or {}).get("status", "draft")
                version = (source.get("content_hash"), cur_status, source.get("source_key"))
                code_changed = doc_id is not None or existing_versions.get(did) != version
                if code_changed and meta.get("category") == "code":
                    if cur_status == "deprecated":
                        removed_code_doc_ids.add(did)
                    else:
                        changed_code_dirs.append(ddir)

            # Dependency-graph-based incremental invalidation & local edge recomputation
            invalidated_doc_ids = {d.name for d in changed_code_dirs} | removed_code_doc_ids
            if invalidated_doc_ids:
                invalidated_list = sorted(invalidated_doc_ids)
                old_sym_ids: list[str] = []
                for batch in chunked(invalidated_list):
                    old_sym_ids.extend(
                        session.execute(
                            select(CodeSymbol.symbol_id).where(CodeSymbol.doc_id.in_(batch))
                        ).scalars().all()
                    )
                for batch in chunked(old_sym_ids):
                    session.execute(delete(SymbolTag).where(SymbolTag.symbol_id.in_(batch)))
                    session.execute(delete(CodeEdge).where(CodeEdge.source_symbol_id.in_(batch)))
                for batch in chunked(invalidated_list):
                    session.execute(delete(CodeSymbol).where(CodeSymbol.doc_id.in_(batch)))

                new_syms, new_edges = _extract_code_for_dirs(
                    root,
                    changed_code_dirs,
                    max_workers=index_workers,
                    check_meta=False,
                )

                _insert_symbols_in_tx(session, new_syms)
                lookup = _build_symbol_lookup(session)
                _insert_edges_in_tx(session, new_edges, lookup)
                recomputed_edges += len(new_edges)
                ast_tags_by_doc.update(_replace_symbol_tags_in_tx(session, new_syms, new_edges, taxonomy))

                # Re-evaluate ONLY incoming edges that pointed to old_sym_ids or were unresolved
                edge_conds = [CodeEdge.resolution_status == "unresolved"]
                if old_sym_ids:
                    for batch in chunked(old_sym_ids):
                        edge_conds.append(CodeEdge.target_symbol_id.in_(batch))
                affected_rows = session.execute(
                    select(
                        CodeEdge.source_symbol_id,
                        CodeEdge.edge_type,
                        CodeEdge.target_name,
                        CodeEdge.line_no,
                        CodeEdge.col_no,
                        CodeEdge.target_symbol_id,
                        CodeEdge.resolution_status,
                    ).where(
                        CodeEdge.edge_type.in_(
                            ("calls", "imports", "extends", "implements", "reads_table", "writes_table")
                        ),
                        or_(*edge_conds),
                    )
                ).all()
                for src_id, etype, tname, lno, cno, cur_tid, cur_status in affected_rows:
                    new_tid, new_status = _resolve_edge_target(tname, etype, lookup)
                    if new_tid != cur_tid or new_status != cur_status:
                        session.execute(
                            update(CodeEdge)
                            .where(
                                CodeEdge.source_symbol_id == src_id,
                                CodeEdge.edge_type == etype,
                                CodeEdge.target_name == tname,
                                CodeEdge.line_no == lno,
                                CodeEdge.col_no == cno,
                            )
                            .values(target_symbol_id=new_tid, resolution_status=new_status)
                        )
                        recomputed_edges += 1

            # Doc tags are finalized only after symbol_tags are settled for this run.
            for ddir in doc_dirs:
                did = ddir.name
                if did not in ast_tags_by_doc and (doc_metas.get(did) or {}).get("category") == "code":
                    ast_tags_by_doc[did] = _symbol_tags_for_doc(session, did)
            precomputed_md_links, precomputed_bodies = _upsert_docs_batch_in_tx(
                session,
                doc_dirs,
                taxonomy=taxonomy,
                ast_tags_by_doc=ast_tags_by_doc,
                doc_metas=doc_metas,
                max_workers=index_workers,
            )
            indexed_docs_count = len(doc_dirs)

            current_fingerprints = {
                row[0]: (row[1], row[2])
                for row in session.execute(
                    select(DocsMeta.doc_id, DocsMeta.base_fingerprint, DocsMeta.status)
                ).all()
            }
            changed_doc_ids = {
                did
                for did in disk_doc_ids
                if current_fingerprints.get(did) != existing_fingerprints.get(did)
            }
            changed_doc_ids |= set(deleted_doc_ids)
            if doc_id:
                changed_doc_ids.add(doc_id)
            _refresh_reference_dependents(session, root, changed_doc_ids)

        review_warning = project_graph_in_tx(
            session,
            root,
            precomputed_md_links=precomputed_md_links,
            precomputed_bodies=precomputed_bodies,
        )
        now = utc_now_iso()
        upsert_rows(
            session,
            IndexMeta,
            [
                {"key": "generation_id", "value": str(new_gen)},
                {"key": "rebuild_state", "value": "ready"},
                {"key": "schema_version", "value": "1.1"},
                {"key": "updated_at", "value": now},
            ],
            conflict_cols=["key"],
        )

        session.commit()
        _export_catalog(session, root, new_gen)

        sym_count = int(session.execute(select(func.count()).select_from(CodeSymbol)).scalar_one())
        edge_count = int(session.execute(select(func.count()).select_from(CodeEdge)).scalar_one())
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    return {
        "generation_id": new_gen,
        "indexed_docs": indexed_docs_count,
        "code_symbols": sym_count,
        "code_edges": edge_count,
        "recomputed_edges": recomputed_edges,
        "rebuild_state": "ready",
        "warnings": [review_warning] if review_warning else [],
    }
