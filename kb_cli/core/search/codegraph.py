"""Structured CodeGraph query engine (symbol, callers, callees, refs, tables, config)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Sequence

from sqlalchemy import exists, func, literal, or_, select
from sqlalchemy.orm import Session, aliased

from kb_cli.core.db import chunked
from kb_cli.core.doc_utils import find_doc_dir
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.models.index import CodeEdge, CodeSymbol, DocEntity, DocsMeta, GraphEdge
from kb_cli.core.search.knowledge_graph import require_graph_projection_ready
from kb_cli.core.search.query import _open_readonly_db


def query_codegraph(
    root: Path,
    *,
    query: str,
    mode: str = "symbol",
    repo_id: str | None = None,
    lang: str | None = None,
    depth: int = 2,
    include_deprecated: bool = False,
    include_rejected: bool = False,
) -> tuple[dict[str, Any], int | None]:
    valid_modes = ("symbol", "callers", "callees", "refs", "tables", "config")
    if mode not in valid_modes:
        raise KBError(code="INVALID_MODE", message=f"Invalid mode '{mode}'. Must be one of {valid_modes}.")

    session, gen_id = _open_readonly_db(root)
    try:
        require_graph_projection_ready(session)
        sym_total = int(session.execute(select(func.count()).select_from(CodeSymbol)).scalar_one())
        if sym_total == 0:
            raise KBError(
                code="CODEGRAPH_NOT_READY",
                message="CodeGraph has no indexed symbols yet. Sync and index a code repository first.",
                exit_code=EXIT_ERROR,
            )

        src_doc = aliased(DocsMeta)
        tgt_sym = aliased(CodeSymbol)
        tgt_doc = aliased(DocsMeta)

        def _not_rejected(edge_cls: Any, src_sym_cls: Any):
            if include_rejected:
                return None
            target_expr = func.coalesce(
                func.concat(literal("sym:"), func.nullif(edge_cls.target_symbol_id, "")),
                func.concat(literal("table:"), src_sym_cls.repo_id, literal(":"), edge_cls.target_name),
            )
            return ~exists(
                select(1).where(
                    GraphEdge.source_node_id == func.concat(literal("sym:"), edge_cls.source_symbol_id),
                    GraphEdge.predicate == edge_cls.edge_type,
                    GraphEdge.target_node_id == target_expr,
                    GraphEdge.effective_state == "rejected",
                )
            )

        def _row_to_sym(s: CodeSymbol) -> dict[str, Any]:
            return {
                "symbol_id": s.symbol_id,
                "doc_id": s.doc_id,
                "repo_id": s.repo_id,
                "commit_sha": s.commit_sha,
                "file_path": s.file_path,
                "lang": s.lang,
                "kind": s.kind,
                "qualified_name": s.qualified_name,
                "signature": s.signature,
                "start_line": s.start_line,
                "end_line": s.end_line,
            }

        def _row_to_edge(e: CodeEdge) -> dict[str, Any]:
            return {
                "source_symbol_id": e.source_symbol_id,
                "edge_type": e.edge_type,
                "target_symbol_id": e.target_symbol_id,
                "target_name": e.target_name,
                "resolution_status": e.resolution_status,
                "commit_sha": e.commit_sha,
                "file_path": e.file_path,
                "line_no": e.line_no,
                "col_no": e.col_no,
            }

        def _common_sym_filters(sym_cls: Any, doc_cls: Any) -> list[Any]:
            conds: list[Any] = []
            if repo_id:
                conds.append(sym_cls.repo_id == repo_id)
            if lang:
                conds.append(sym_cls.lang == lang)
            if not include_deprecated:
                conds.append(or_(doc_cls.status.is_(None), doc_cls.status != "deprecated"))
            return conds

        symbols: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        upper_q = f"%{query.upper()}%"

        if mode in ("tables", "config"):
            edge_types = ("reads_table", "writes_table") if mode == "tables" else ("uses_config",)
            stmt = (
                select(CodeEdge)
                .join(CodeSymbol, CodeEdge.source_symbol_id == CodeSymbol.symbol_id)
                .outerjoin(src_doc, CodeSymbol.doc_id == src_doc.doc_id)
                .where(
                    CodeEdge.edge_type.in_(edge_types),
                    func.upper(CodeEdge.target_name).like(upper_q),
                    *_common_sym_filters(CodeSymbol, src_doc),
                )
            )
            rej = _not_rejected(CodeEdge, CodeSymbol)
            if rej is not None:
                stmt = stmt.where(rej)
            stmt = stmt.order_by(CodeEdge.file_path, CodeEdge.line_no, CodeEdge.col_no)
            erows = session.execute(stmt).scalars().all()
            edges = [_row_to_edge(r) for r in erows]
            src_ids = list({e["source_symbol_id"] for e in edges})
            for batch in chunked(src_ids):
                srows = session.execute(select(CodeSymbol).where(CodeSymbol.symbol_id.in_(batch))).scalars().all()
                symbols.extend(_row_to_sym(r) for r in srows)
            return {
                "query": query,
                "mode": mode,
                "symbols": symbols,
                "edges": edges,
            }, gen_id

        # Symbol lookup first
        s_stmt = (
            select(CodeSymbol)
            .outerjoin(src_doc, CodeSymbol.doc_id == src_doc.doc_id)
            .where(
                or_(
                    func.upper(CodeSymbol.name).like(upper_q),
                    func.upper(CodeSymbol.qualified_name).like(upper_q),
                    func.upper(CodeSymbol.file_path).like(upper_q),
                    CodeSymbol.symbol_id == query,
                ),
                *_common_sym_filters(CodeSymbol, src_doc),
            )
            .order_by(CodeSymbol.qualified_name, CodeSymbol.start_line)
        )
        srows = session.execute(s_stmt).scalars().all()
        symbols = [_row_to_sym(r) for r in srows]
        seed_ids = [s["symbol_id"] for s in symbols]

        if mode == "symbol":
            return {
                "query": query,
                "mode": mode,
                "symbols": symbols,
                "edges": [],
            }, gen_id

        # Traverse callers / callees / refs up to depth
        seen_edges: set[tuple[Any, ...]] = set()
        visited_syms = set(seed_ids)
        frontier = list(seed_ids)

        for _ in range(max(1, depth)):
            if not frontier and mode != "callers":
                break
            next_frontier: list[str] = []

            if mode in ("callers", "refs"):
                crows: list[CodeEdge] = []
                if frontier:
                    for batch in chunked(frontier):
                        c_stmt = (
                            select(CodeEdge)
                            .join(CodeSymbol, CodeEdge.source_symbol_id == CodeSymbol.symbol_id)
                            .outerjoin(src_doc, CodeSymbol.doc_id == src_doc.doc_id)
                            .outerjoin(tgt_sym, CodeEdge.target_symbol_id == tgt_sym.symbol_id)
                            .outerjoin(tgt_doc, tgt_sym.doc_id == tgt_doc.doc_id)
                            .where(
                                or_(
                                    CodeEdge.target_symbol_id.in_(batch),
                                    func.upper(CodeEdge.target_name).like(upper_q),
                                ),
                                *_common_sym_filters(CodeSymbol, src_doc),
                            )
                        )
                        if not include_deprecated:
                            c_stmt = c_stmt.where(or_(tgt_doc.status.is_(None), tgt_doc.status != "deprecated"))
                        rej = _not_rejected(CodeEdge, CodeSymbol)
                        if rej is not None:
                            c_stmt = c_stmt.where(rej)
                        crows.extend(session.execute(c_stmt).scalars().all())
                else:
                    c_stmt = (
                        select(CodeEdge)
                        .join(CodeSymbol, CodeEdge.source_symbol_id == CodeSymbol.symbol_id)
                        .outerjoin(src_doc, CodeSymbol.doc_id == src_doc.doc_id)
                        .outerjoin(tgt_sym, CodeEdge.target_symbol_id == tgt_sym.symbol_id)
                        .outerjoin(tgt_doc, tgt_sym.doc_id == tgt_doc.doc_id)
                        .where(
                            func.upper(CodeEdge.target_name).like(upper_q),
                            *_common_sym_filters(CodeSymbol, src_doc),
                        )
                    )
                    if not include_deprecated:
                        c_stmt = c_stmt.where(or_(tgt_doc.status.is_(None), tgt_doc.status != "deprecated"))
                    rej = _not_rejected(CodeEdge, CodeSymbol)
                    if rej is not None:
                        c_stmt = c_stmt.where(rej)
                    crows = list(session.execute(c_stmt).scalars().all())
                for r in crows:
                    key = (r.source_symbol_id, r.edge_type, r.target_name, r.line_no, r.col_no)
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append(_row_to_edge(r))
                    if r.source_symbol_id not in visited_syms:
                        visited_syms.add(r.source_symbol_id)
                        next_frontier.append(r.source_symbol_id)

            if mode in ("callees", "refs") and frontier:
                crows = []
                for batch in chunked(frontier):
                    c_stmt = (
                        select(CodeEdge)
                        .join(CodeSymbol, CodeEdge.source_symbol_id == CodeSymbol.symbol_id)
                        .outerjoin(src_doc, CodeSymbol.doc_id == src_doc.doc_id)
                        .outerjoin(tgt_sym, CodeEdge.target_symbol_id == tgt_sym.symbol_id)
                        .outerjoin(tgt_doc, tgt_sym.doc_id == tgt_doc.doc_id)
                        .where(
                            CodeEdge.source_symbol_id.in_(batch),
                            *_common_sym_filters(CodeSymbol, src_doc),
                        )
                    )
                    if not include_deprecated:
                        c_stmt = c_stmt.where(or_(tgt_doc.status.is_(None), tgt_doc.status != "deprecated"))
                    rej = _not_rejected(CodeEdge, CodeSymbol)
                    if rej is not None:
                        c_stmt = c_stmt.where(rej)
                    crows.extend(session.execute(c_stmt).scalars().all())
                for r in crows:
                    key = (r.source_symbol_id, r.edge_type, r.target_name, r.line_no, r.col_no)
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append(_row_to_edge(r))
                    if r.target_symbol_id and r.target_symbol_id not in visited_syms:
                        visited_syms.add(r.target_symbol_id)
                        next_frontier.append(r.target_symbol_id)

            frontier = next_frontier

        # Add any newly discovered symbols to symbols list
        extra_ids = [sid for sid in visited_syms if sid not in {s["symbol_id"] for s in symbols}]
        for batch in chunked(extra_ids):
            for r in session.execute(select(CodeSymbol).where(CodeSymbol.symbol_id.in_(batch))).scalars().all():
                symbols.append(_row_to_sym(r))

        return {
            "query": query,
            "mode": mode,
            "symbols": symbols,
            "edges": edges,
        }, gen_id
    finally:
        session.close()


def get_doc_codegraph(root: Path, doc_id: str) -> tuple[dict[str, Any], int | None]:
    """Return all CodeGraph symbols, outgoing edges, and incoming caller/ref edges for a doc_id."""
    session, gen_id = _open_readonly_db(root)
    try:
        require_graph_projection_ready(session)
        srows = session.execute(
            select(CodeSymbol)
            .where(CodeSymbol.doc_id == doc_id)
            .order_by(CodeSymbol.start_line, CodeSymbol.qualified_name)
        ).scalars().all()
        symbols = [
            {
                "symbol_id": r.symbol_id,
                "doc_id": r.doc_id,
                "repo_id": r.repo_id,
                "commit_sha": r.commit_sha,
                "file_path": r.file_path,
                "lang": r.lang,
                "kind": r.kind,
                "qualified_name": r.qualified_name,
                "signature": r.signature,
                "start_line": r.start_line,
                "end_line": r.end_line,
            }
            for r in srows
        ]
        sym_ids = [s["symbol_id"] for s in symbols]
        outgoing_edges: list[dict[str, Any]] = []
        incoming_edges: list[dict[str, Any]] = []
        if sym_ids:
            ss = aliased(CodeSymbol)
            ts = aliased(CodeSymbol)
            td = aliased(DocsMeta)
            sd = aliased(DocsMeta)

            out_target_expr = func.coalesce(
                func.concat(literal("sym:"), func.nullif(CodeEdge.target_symbol_id, "")),
                func.concat(literal("table:"), ss.repo_id, literal(":"), CodeEdge.target_name),
            )
            out_not_rejected = ~exists(
                select(1).where(
                    GraphEdge.source_node_id == func.concat(literal("sym:"), CodeEdge.source_symbol_id),
                    GraphEdge.predicate == CodeEdge.edge_type,
                    GraphEdge.target_node_id == out_target_expr,
                    GraphEdge.effective_state == "rejected",
                )
            )
            for batch in chunked(sym_ids):
                out_rows = session.execute(
                    select(
                        CodeEdge,
                        ts.doc_id.label("target_doc_id"),
                        ts.qualified_name.label("target_qname"),
                    )
                    .join(ss, CodeEdge.source_symbol_id == ss.symbol_id)
                    .outerjoin(ts, CodeEdge.target_symbol_id == ts.symbol_id)
                    .outerjoin(td, ts.doc_id == td.doc_id)
                    .where(
                        CodeEdge.source_symbol_id.in_(batch),
                        or_(td.status.is_(None), td.status != "deprecated"),
                        out_not_rejected,
                    )
                    .order_by(CodeEdge.line_no, CodeEdge.col_no)
                ).all()
                for e, target_doc_id, target_qname in out_rows:
                    outgoing_edges.append(
                        {
                            "source_symbol_id": e.source_symbol_id,
                            "edge_type": e.edge_type,
                            "target_symbol_id": e.target_symbol_id,
                            "target_name": e.target_name,
                            "target_doc_id": target_doc_id,
                            "target_qname": target_qname,
                            "resolution_status": e.resolution_status,
                            "file_path": e.file_path,
                            "line_no": e.line_no,
                            "col_no": e.col_no,
                        }
                    )

            in_not_rejected = ~exists(
                select(1).where(
                    GraphEdge.source_node_id == func.concat(literal("sym:"), CodeEdge.source_symbol_id),
                    GraphEdge.predicate == CodeEdge.edge_type,
                    GraphEdge.target_node_id == func.concat(literal("sym:"), CodeEdge.target_symbol_id),
                    GraphEdge.effective_state == "rejected",
                )
            )
            for batch in chunked(sym_ids):
                in_rows = session.execute(
                    select(
                        CodeEdge,
                        ss.doc_id.label("source_doc_id"),
                        ss.qualified_name.label("source_qname"),
                    )
                    .join(ss, CodeEdge.source_symbol_id == ss.symbol_id)
                    .outerjoin(sd, ss.doc_id == sd.doc_id)
                    .where(
                        CodeEdge.target_symbol_id.in_(batch),
                        ss.doc_id != doc_id,
                        or_(sd.status.is_(None), sd.status != "deprecated"),
                        in_not_rejected,
                    )
                    .order_by(ss.file_path, CodeEdge.line_no)
                ).all()
                for e, source_doc_id, source_qname in in_rows:
                    incoming_edges.append(
                        {
                            "source_symbol_id": e.source_symbol_id,
                            "source_doc_id": source_doc_id,
                            "source_qname": source_qname,
                            "edge_type": e.edge_type,
                            "target_symbol_id": e.target_symbol_id,
                            "target_name": e.target_name,
                            "resolution_status": e.resolution_status,
                            "file_path": e.file_path,
                            "line_no": e.line_no,
                            "col_no": e.col_no,
                        }
                    )

        return {
            "doc_id": doc_id,
            "symbols": symbols,
            "outgoing_edges": outgoing_edges,
            "incoming_edges": incoming_edges,
        }, gen_id
    finally:
        session.close()


def _collect_doc_to_code_matches(
    session: Session,
    *,
    doc_text: str,
    doc_rows: dict[str, dict[str, Any]],
    existing_targets: set[str],
    sym_rows: Sequence[Any] | None = None,
) -> dict[str, tuple[float, str]]:
    """Find code doc_ids referenced by a non-code document's text."""
    doc_text_lower = doc_text.lower()
    if sym_rows is None:
        resolved_sym_rows: Sequence[Any] = session.execute(
            select(
                CodeSymbol.doc_id,
                CodeSymbol.file_path,
                CodeSymbol.name,
                CodeSymbol.qualified_name,
                CodeSymbol.kind,
            )
        ).mappings().all()
    else:
        resolved_sym_rows = sym_rows

    matches: dict[str, tuple[float, str]] = {}

    def _record(tid: str, score: float, reason: str) -> None:
        if tid in existing_targets or tid not in doc_rows:
            return
        cur = matches.get(tid)
        if cur is None or score > cur[0]:
            matches[tid] = (score, reason)

    for sr in resolved_sym_rows:
        tid = sr["doc_id"]
        if tid in existing_targets or tid not in doc_rows:
            continue
        fpath = str(sr["file_path"] or "")
        fname = Path(fpath).name if fpath else ""
        if fpath and len(fpath) >= 5 and fpath.lower() in doc_text_lower:
            _record(tid, 10.0, f"文档提及代码路径 `{fpath}`")
        elif fname and len(fname) >= 6 and fname.lower() in doc_text_lower:
            _record(tid, 7.0, f"文档提及代码文件 `{fname}`")
        elif sr["kind"] in ("class", "interface", "function", "table"):
            sname = str(sr["name"] or "")
            if len(sname) >= 6 and re.search(rf"\b{re.escape(sname)}\b", doc_text):
                _record(tid, 6.0, f"文档提及代码符号 `{sname}`")
    return matches


def _collect_code_to_doc_matches(
    session: Session,
    *,
    root: Path,
    doc_id: str,
    doc_rows: dict[str, dict[str, Any]],
    existing_targets: set[str],
    doc_texts: dict[str, str] | None = None,
) -> dict[str, tuple[str, float, str]]:
    """Find non-code doc_ids that reference symbols/paths belonging to code `doc_id`."""
    own_syms = session.execute(
        select(CodeSymbol.symbol_id, CodeSymbol.file_path, CodeSymbol.name, CodeSymbol.kind).where(
            CodeSymbol.doc_id == doc_id
        )
    ).mappings().all()
    if not own_syms:
        return {}
    own_paths = {str(s["file_path"] or "") for s in own_syms if s["file_path"]}
    own_fnames = {Path(p).name for p in own_paths if len(Path(p).name) >= 6}
    own_names = {
        str(s["name"] or "")
        for s in own_syms
        if s["kind"] in ("class", "interface", "function", "table") and len(str(s["name"] or "")) >= 6
    }

    matches: dict[str, tuple[str, float, str]] = {}
    for tid, info in doc_rows.items():
        if tid in existing_targets or info.get("category") == "code":
            continue
        t_text = doc_texts.get(tid) if doc_texts is not None else None
        if t_text is None:
            tmd = root / info["path"] / "doc.md"
            if not tmd.is_file():
                continue
            t_text = tmd.read_text(encoding="utf-8", errors="replace")
            if doc_texts is not None:
                doc_texts[tid] = t_text
        t_lower = t_text.lower()
        matched_path = next((p for p in own_paths if len(p) >= 5 and p.lower() in t_lower), None)
        if matched_path:
            matches[tid] = ("implements", 10.0, f"该文档提及本代码路径 `{matched_path}`")
            continue
        matched_fn = next((fn for fn in own_fnames if fn.lower() in t_lower), None)
        if matched_fn:
            matches[tid] = ("implements", 7.0, f"该文档提及本代码文件 `{matched_fn}`")
            continue
        matched_sym = next((sn for sn in own_names if re.search(rf"\b{re.escape(sn)}\b", t_text)), None)
        if matched_sym:
            matches[tid] = ("implements", 6.0, f"该文档提及本代码符号 `{matched_sym}`")
    return matches


def _collect_shared_entity_matches(
    session: Session,
    *,
    doc_id: str,
    cur_cat: str | None,
    doc_rows: dict[str, dict[str, Any]],
    existing_targets: set[str],
) -> dict[str, tuple[str, float, str]]:
    """Find related docs sharing entities with `doc_id` (excluding code <-> code)."""
    e1 = aliased(DocEntity)
    e2 = aliased(DocEntity)
    rows = session.execute(
        select(e2.doc_id, e1.entity)
        .distinct()
        .join(e2, (e1.entity_lower == e2.entity_lower) & (e1.doc_id != e2.doc_id))
        .where(e1.doc_id == doc_id, func.length(e1.entity) >= 4)
    ).all()
    grouped: dict[str, list[str]] = {}
    for other_id, ent in rows:
        grouped.setdefault(other_id, []).append(ent)

    matches: dict[str, tuple[str, float, str]] = {}
    for other_id, ents in grouped.items():
        if other_id in existing_targets or other_id not in doc_rows:
            continue
        other_cat = doc_rows[other_id].get("category")
        if cur_cat == "code" and other_cat == "code":
            continue
        shared_list = [s for s in ents if s][:3]
        if shared_list:
            matches[other_id] = (
                "references",
                4.0 + min(3.0, float(len(shared_list))),
                f"共享实体: {', '.join(shared_list)}",
            )
    return matches


def suggest_doc_relations(root: Path, doc_id: str, limit: int = 15) -> list[dict[str, Any]]:
    """Suggest document <-> code and doc <-> doc (non-code2code) relations for doc_id."""
    ddir = find_doc_dir(root, doc_id)
    if not ddir or not (ddir / "doc.meta.json").is_file():
        return []
    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    existing_targets = {
        str(r.get("target_doc_id") or "")
        for r in (meta.get("relations") or [])
        if r.get("target_doc_id")
    }
    existing_targets.add(doc_id)

    doc_text_parts = []
    for fname in ("doc.md", "extraction.md"):
        fp = ddir / fname
        if fp.is_file():
            doc_text_parts.append(fp.read_text(encoding="utf-8", errors="replace"))
    doc_text = "\n".join(doc_text_parts)

    session, _ = _open_readonly_db(root)
    try:
        existing_targets.update(
            str(target_nid)[4:]
            for target_nid in session.execute(
                select(GraphEdge.target_node_id).where(
                    GraphEdge.source_node_id == f"doc:{doc_id}",
                    GraphEdge.target_node_id.like("doc:%"),
                    GraphEdge.effective_state == "active",
                )
            ).scalars().all()
        )
        doc_rows = {
            r["doc_id"]: dict(r)
            for r in session.execute(
                select(
                    DocsMeta.doc_id,
                    DocsMeta.path,
                    DocsMeta.title,
                    DocsMeta.category,
                    DocsMeta.scenario,
                    DocsMeta.status,
                ).where(DocsMeta.status != "deprecated")
            ).mappings().all()
        }
        candidates: dict[str, dict[str, Any]] = {}

        def _add_cand(tid: str, rel_type: str, score: float, reason: str) -> None:
            if tid in existing_targets or tid not in doc_rows:
                return
            info = doc_rows[tid]
            cur = candidates.get(tid)
            if cur is None or score > cur["score"]:
                candidates[tid] = {
                    "target_doc_id": tid,
                    "title": info["title"],
                    "category": info["category"],
                    "scenario": info["scenario"],
                    "suggested_type": rel_type,
                    "score": score,
                    "reason": reason,
                }

        cur_cat = meta.get("category")
        if cur_cat != "code":
            for tid, (score, reason) in _collect_doc_to_code_matches(
                session,
                doc_text=doc_text,
                doc_rows=doc_rows,
                existing_targets=existing_targets,
            ).items():
                _add_cand(tid, "references", score, reason)
        else:
            for tid, (rel_type, score, reason) in _collect_code_to_doc_matches(
                session,
                root=root,
                doc_id=doc_id,
                doc_rows=doc_rows,
                existing_targets=existing_targets,
            ).items():
                _add_cand(tid, rel_type, score, reason)

        for tid, (rel_type, score, reason) in _collect_shared_entity_matches(
            session,
            doc_id=doc_id,
            cur_cat=cur_cat,
            doc_rows=doc_rows,
            existing_targets=existing_targets,
        ).items():
            _add_cand(tid, rel_type, score, reason)

        ranked = sorted(candidates.values(), key=lambda c: (-c["score"], c["target_doc_id"]))
        return ranked[:limit]
    finally:
        session.close()
