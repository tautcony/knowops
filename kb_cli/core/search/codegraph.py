"""Structured CodeGraph query engine (symbol, callers, callees, refs, tables, config)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import find_doc_dir

from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.search.query import _open_readonly_db, resolve_include_needs_review


def query_codegraph(
    root: Path,
    *,
    query: str,
    mode: str = "symbol",
    repo_id: str | None = None,
    lang: str | None = None,
    depth: int = 2,
    include_needs_review: bool | None = None,
) -> tuple[dict[str, Any], int | None]:
    valid_modes = ("symbol", "callers", "callees", "refs", "tables", "config")
    if mode not in valid_modes:
        raise KBError(code="INVALID_MODE", message=f"Invalid mode '{mode}'. Must be one of {valid_modes}.")

    inc_nr = resolve_include_needs_review(root, include_needs_review)
    conn, gen_id = _open_readonly_db(root)
    try:
        sym_total = conn.execute("SELECT COUNT(*) FROM code_symbols").fetchone()[0]
        if sym_total == 0:
            raise KBError(
                code="CODEGRAPH_NOT_READY",
                message="CodeGraph has no indexed symbols yet. Sync and index a code repository first.",
                exit_code=EXIT_ERROR,
            )

        nr_filter = "" if inc_nr else "AND (d.update_state IS NULL OR d.update_state != 'needs_review')"
        repo_filter = "AND s.repo_id = ?" if repo_id else ""
        lang_filter = "AND s.lang = ?" if lang else ""
        extra_params: list[Any] = []
        if repo_id:
            extra_params.append(repo_id)
        if lang:
            extra_params.append(lang)

        def _row_to_sym(r: Any) -> dict[str, Any]:
            return {
                "symbol_id": r["symbol_id"],
                "doc_id": r["doc_id"],
                "repo_id": r["repo_id"],
                "commit_sha": r["commit_sha"],
                "file_path": r["file_path"],
                "lang": r["lang"],
                "kind": r["kind"],
                "qualified_name": r["qualified_name"],
                "signature": r["signature"],
                "start_line": r["start_line"],
                "end_line": r["end_line"],
            }

        def _row_to_edge(r: Any) -> dict[str, Any]:
            return {
                "source_symbol_id": r["source_symbol_id"],
                "edge_type": r["edge_type"],
                "target_symbol_id": r["target_symbol_id"],
                "target_name": r["target_name"],
                "resolution_status": r["resolution_status"],
                "commit_sha": r["commit_sha"],
                "file_path": r["file_path"],
                "line_no": r["line_no"],
                "col_no": r["col_no"],
            }

        symbols: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []

        if mode in ("tables", "config"):
            edge_types = ("reads_table", "writes_table") if mode == "tables" else ("uses_config",)
            placeholders = ",".join("?" for _ in edge_types)
            erows = conn.execute(
                f"""
                SELECT e.*
                FROM code_edges e
                JOIN code_symbols s ON e.source_symbol_id = s.symbol_id
                LEFT JOIN docs_meta d ON s.doc_id = d.doc_id
                WHERE e.edge_type IN ({placeholders})
                  AND UPPER(e.target_name) LIKE UPPER(?)
                  {repo_filter} {lang_filter} {nr_filter}
                ORDER BY e.file_path, e.line_no, e.col_no
                """,
                [*edge_types, f"%{query}%", *extra_params],
            ).fetchall()
            edges = [_row_to_edge(r) for r in erows]
            src_ids = list({e["source_symbol_id"] for e in edges})
            if src_ids:
                ph = ",".join("?" for _ in src_ids)
                srows = conn.execute(f"SELECT * FROM code_symbols WHERE symbol_id IN ({ph})", src_ids).fetchall()
                symbols = [_row_to_sym(r) for r in srows]
            return {
                "query": query,
                "mode": mode,
                "symbols": symbols,
                "edges": edges,
            }, gen_id

        # Symbol lookup first
        srows = conn.execute(
            f"""
            SELECT s.*
            FROM code_symbols s
            LEFT JOIN docs_meta d ON s.doc_id = d.doc_id
            WHERE (
                UPPER(s.name) LIKE UPPER(?)
                OR UPPER(s.qualified_name) LIKE UPPER(?)
                OR UPPER(s.file_path) LIKE UPPER(?)
                OR s.symbol_id = ?
            )
              {repo_filter} {lang_filter} {nr_filter}
            ORDER BY s.qualified_name, s.start_line
            """,
            [f"%{query}%", f"%{query}%", f"%{query}%", query, *extra_params],
        ).fetchall()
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
                if frontier:
                    ph = ",".join("?" for _ in frontier)
                    crows = conn.execute(
                        f"""
                        SELECT e.* FROM code_edges e
                        JOIN code_symbols s ON e.source_symbol_id = s.symbol_id
                        LEFT JOIN docs_meta d ON s.doc_id = d.doc_id
                        WHERE (e.target_symbol_id IN ({ph}) OR UPPER(e.target_name) LIKE UPPER(?))
                          {repo_filter} {lang_filter} {nr_filter}
                        """,
                        [*frontier, f"%{query}%", *extra_params],
                    ).fetchall()
                else:
                    crows = conn.execute(
                        f"""
                        SELECT e.* FROM code_edges e
                        JOIN code_symbols s ON e.source_symbol_id = s.symbol_id
                        LEFT JOIN docs_meta d ON s.doc_id = d.doc_id
                        WHERE UPPER(e.target_name) LIKE UPPER(?)
                          {repo_filter} {lang_filter} {nr_filter}
                        """,
                        [f"%{query}%", *extra_params],
                    ).fetchall()
                for r in crows:
                    key = (r["source_symbol_id"], r["edge_type"], r["target_name"], r["line_no"], r["col_no"])
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append(_row_to_edge(r))
                    if r["source_symbol_id"] not in visited_syms:
                        visited_syms.add(r["source_symbol_id"])
                        next_frontier.append(r["source_symbol_id"])

            if mode in ("callees", "refs") and frontier:
                ph = ",".join("?" for _ in frontier)
                crows = conn.execute(
                    f"""
                    SELECT e.* FROM code_edges e
                    JOIN code_symbols s ON e.source_symbol_id = s.symbol_id
                    LEFT JOIN docs_meta d ON s.doc_id = d.doc_id
                    WHERE e.source_symbol_id IN ({ph})
                      {repo_filter} {lang_filter} {nr_filter}
                    """,
                    [*frontier, *extra_params],
                ).fetchall()
                for r in crows:
                    key = (r["source_symbol_id"], r["edge_type"], r["target_name"], r["line_no"], r["col_no"])
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append(_row_to_edge(r))
                    if r["target_symbol_id"] and r["target_symbol_id"] not in visited_syms:
                        visited_syms.add(r["target_symbol_id"])
                        next_frontier.append(r["target_symbol_id"])

            frontier = next_frontier

        # Add any newly discovered symbols to symbols list
        extra_ids = [sid for sid in visited_syms if sid not in {s["symbol_id"] for s in symbols}]
        if extra_ids:
            ph = ",".join("?" for _ in extra_ids)
            for r in conn.execute(f"SELECT * FROM code_symbols WHERE symbol_id IN ({ph})", extra_ids).fetchall():
                symbols.append(_row_to_sym(r))

        return {
            "query": query,
            "mode": mode,
            "symbols": symbols,
            "edges": edges,
        }, gen_id
    finally:
        conn.close()


def get_doc_codegraph(root: Path, doc_id: str) -> tuple[dict[str, Any], int | None]:
    """Return all CodeGraph symbols, outgoing edges, and incoming caller/ref edges for a doc_id."""
    conn, gen_id = _open_readonly_db(root)
    try:
        srows = conn.execute(
            "SELECT * FROM code_symbols WHERE doc_id = ? ORDER BY start_line, qualified_name",
            (doc_id,),
        ).fetchall()
        symbols = [
            {
                "symbol_id": r["symbol_id"],
                "doc_id": r["doc_id"],
                "repo_id": r["repo_id"],
                "commit_sha": r["commit_sha"],
                "file_path": r["file_path"],
                "lang": r["lang"],
                "kind": r["kind"],
                "qualified_name": r["qualified_name"],
                "signature": r["signature"],
                "start_line": r["start_line"],
                "end_line": r["end_line"],
            }
            for r in srows
        ]
        sym_ids = [s["symbol_id"] for s in symbols]
        outgoing_edges: list[dict[str, Any]] = []
        incoming_edges: list[dict[str, Any]] = []
        if sym_ids:
            ph = ",".join("?" for _ in sym_ids)
            out_rows = conn.execute(
                f"""
                SELECT e.*, ts.doc_id AS target_doc_id, ts.qualified_name AS target_qname
                FROM code_edges e
                LEFT JOIN code_symbols ts ON e.target_symbol_id = ts.symbol_id
                WHERE e.source_symbol_id IN ({ph})
                ORDER BY e.line_no, e.col_no
                """,
                sym_ids,
            ).fetchall()
            outgoing_edges = [
                {
                    "source_symbol_id": r["source_symbol_id"],
                    "edge_type": r["edge_type"],
                    "target_symbol_id": r["target_symbol_id"],
                    "target_name": r["target_name"],
                    "target_doc_id": r["target_doc_id"],
                    "target_qname": r["target_qname"],
                    "resolution_status": r["resolution_status"],
                    "file_path": r["file_path"],
                    "line_no": r["line_no"],
                    "col_no": r["col_no"],
                }
                for r in out_rows
            ]

            in_rows = conn.execute(
                f"""
                SELECT e.*, ss.doc_id AS source_doc_id, ss.qualified_name AS source_qname
                FROM code_edges e
                JOIN code_symbols ss ON e.source_symbol_id = ss.symbol_id
                WHERE e.target_symbol_id IN ({ph}) AND ss.doc_id != ?
                ORDER BY ss.file_path, e.line_no
                """,
                [*sym_ids, doc_id],
            ).fetchall()
            incoming_edges = [
                {
                    "source_symbol_id": r["source_symbol_id"],
                    "source_doc_id": r["source_doc_id"],
                    "source_qname": r["source_qname"],
                    "edge_type": r["edge_type"],
                    "target_symbol_id": r["target_symbol_id"],
                    "target_name": r["target_name"],
                    "resolution_status": r["resolution_status"],
                    "file_path": r["file_path"],
                    "line_no": r["line_no"],
                    "col_no": r["col_no"],
                }
                for r in in_rows
            ]

        return {
            "doc_id": doc_id,
            "symbols": symbols,
            "outgoing_edges": outgoing_edges,
            "incoming_edges": incoming_edges,
        }, gen_id
    finally:
        conn.close()


def _collect_doc_to_code_matches(
    conn: sqlite3.Connection,
    *,
    doc_text: str,
    doc_rows: dict[str, dict[str, Any]],
    existing_targets: set[str],
    sym_rows: list[sqlite3.Row] | None = None,
) -> dict[str, tuple[float, str]]:
    """Find code doc_ids referenced by a non-code document's text."""
    doc_text_lower = doc_text.lower()
    if sym_rows is None:
        sym_rows = conn.execute(
            "SELECT doc_id, file_path, name, qualified_name, kind FROM code_symbols"
        ).fetchall()

    matches: dict[str, tuple[float, str]] = {}

    def _record(tid: str, score: float, reason: str) -> None:
        if tid in existing_targets or tid not in doc_rows:
            return
        cur = matches.get(tid)
        if cur is None or score > cur[0]:
            matches[tid] = (score, reason)

    for sr in sym_rows:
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
    conn: sqlite3.Connection,
    *,
    root: Path,
    doc_id: str,
    doc_rows: dict[str, dict[str, Any]],
    existing_targets: set[str],
    doc_texts: dict[str, str] | None = None,
) -> dict[str, tuple[str, float, str]]:
    """Find non-code doc_ids that reference symbols/paths belonging to code `doc_id`."""
    own_syms = conn.execute(
        "SELECT symbol_id, file_path, name, kind FROM code_symbols WHERE doc_id = ?",
        (doc_id,),
    ).fetchall()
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
    conn: sqlite3.Connection,
    *,
    doc_id: str,
    cur_cat: str | None,
    doc_rows: dict[str, dict[str, Any]],
    existing_targets: set[str],
) -> dict[str, tuple[str, float, str]]:
    """Find related docs sharing entities with `doc_id` (excluding code <-> code)."""
    ent_rows = conn.execute(
        """
        SELECT e2.doc_id AS other_doc_id, GROUP_CONCAT(DISTINCT e1.entity) AS shared
        FROM doc_entities e1
        JOIN doc_entities e2 ON e1.entity_lower = e2.entity_lower AND e1.doc_id != e2.doc_id
        WHERE e1.doc_id = ? AND LENGTH(e1.entity) >= 4
        GROUP BY e2.doc_id
        """,
        (doc_id,),
    ).fetchall()
    matches: dict[str, tuple[str, float, str]] = {}
    for er in ent_rows:
        other_id = er["other_doc_id"]
        if other_id in existing_targets or other_id not in doc_rows:
            continue
        other_cat = doc_rows[other_id].get("category")
        if cur_cat == "code" and other_cat == "code":
            continue
        shared_list = [s for s in str(er["shared"] or "").split(",") if s][:3]
        if shared_list:
            matches[other_id] = (
                "references",
                4.0 + min(3.0, float(len(shared_list))),
                f"共享实体: {', '.join(shared_list)}",
            )
    return matches


def materialize_draft_relations(root: Path, doc_id: str | None = None, *, limit_per_doc: int = 15) -> int:
    """Auto-materialize inferred doc <-> code and doc <-> doc relations as `draft` in doc.meta.json & doc_relations."""
    from kb_cli.core.db import index_db_file, open_index_db
    from kb_cli.core.search.knowledge_graph import project_graph_in_tx

    if not index_db_file(root).is_file():
        return 0
    conn, _ = open_index_db(root)
    added = 0
    try:
        doc_rows = {
            r["doc_id"]: dict(r)
            for r in conn.execute(
                "SELECT doc_id, path, title, category, scenario, status FROM docs_meta WHERE status != 'deprecated'"
            ).fetchall()
        }
        if not doc_rows:
            return 0
        sym_rows = conn.execute(
            "SELECT doc_id, file_path, name, qualified_name, kind FROM code_symbols"
        ).fetchall()
        doc_texts: dict[str, str] = {}
        derived_targets: dict[str, set[str]] = {}
        for src_id, target_id in conn.execute(
            "SELECT source_doc_id, target_doc_id FROM doc_relations WHERE origin != 'metadata'"
        ):
            derived_targets.setdefault(src_id, set()).add(target_id)

        target_ids = [doc_id] if (doc_id and doc_id in doc_rows) else list(doc_rows.keys())
        for did in target_ids:
            info = doc_rows[did]
            ddir = root / info["path"]
            meta_path = ddir / "doc.meta.json"
            if not meta_path.is_file():
                continue
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            existing_rels = list(meta.get("relations") or [])
            existing_targets = {
                str(r.get("target_doc_id") or "")
                for r in existing_rels
                if r.get("target_doc_id")
            }
            existing_targets.add(did)
            existing_targets.update(derived_targets.get(did, ()))

            doc_text_parts = []
            for fname in ("doc.md", "extraction.md"):
                fp = ddir / fname
                if fp.is_file():
                    doc_text_parts.append(fp.read_text(encoding="utf-8", errors="replace"))
            doc_text = "\n".join(doc_text_parts)

            candidates: dict[str, tuple[str, float, str]] = {}

            def _record(tid: str, rel_type: str, score: float, reason: str) -> None:
                cur = candidates.get(tid)
                if cur is None or score > cur[1]:
                    candidates[tid] = (rel_type, score, reason)

            cur_cat = info.get("category")
            if cur_cat != "code" and sym_rows and doc_text.strip():
                for tid, (score, reason) in _collect_doc_to_code_matches(
                    conn,
                    doc_text=doc_text,
                    doc_rows=doc_rows,
                    existing_targets=existing_targets,
                    sym_rows=sym_rows,
                ).items():
                    _record(tid, "references", score, reason)
            elif cur_cat == "code" and sym_rows:
                for tid, (rel_type, score, reason) in _collect_code_to_doc_matches(
                    conn,
                    root=root,
                    doc_id=did,
                    doc_rows=doc_rows,
                    existing_targets=existing_targets,
                    doc_texts=doc_texts,
                ).items():
                    _record(tid, rel_type, score, reason)

            for tid, (rel_type, score, reason) in _collect_shared_entity_matches(
                conn,
                doc_id=did,
                cur_cat=cur_cat,
                doc_rows=doc_rows,
                existing_targets=existing_targets,
            ).items():
                _record(tid, rel_type, score, reason)

            if not candidates:
                continue

            ranked = sorted(candidates.items(), key=lambda item: (-item[1][1], item[0]))[:limit_per_doc]
            for tid, (rel_type, _score, reason) in ranked:
                existing_rels.append(
                    {
                        "type": rel_type,
                        "target_doc_id": tid,
                        "status": "draft",
                        "note": reason,
                    }
                )
                conn.execute(
                    "INSERT OR IGNORE INTO doc_relations (source_doc_id, relation_type, target_doc_id, note, status) VALUES (?, ?, ?, ?, ?)",
                    (did, rel_type, tid, reason, "draft"),
                )
                added += 1

            # Draft suggestions are not authoritative content edits: keep `governance.revision`
            # untouched so optimistic-lock callers do not see a revision bump on every index.
            meta["relations"] = existing_rels
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        if added:
            generation_row = conn.execute("SELECT value FROM index_meta WHERE key='generation_id'").fetchone()
            generation_id = int(generation_row[0]) + 1 if generation_row else 1
            project_graph_in_tx(conn, root)
            conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES('generation_id',?)", (str(generation_id),))
            conn.commit()
            from kb_cli.core.search.index import _export_catalog

            _export_catalog(conn, root, generation_id)
    finally:
        conn.close()
    return added


def materialize_doc2code_draft_relations(root: Path) -> int:
    """Auto-link docs to related code/docs as `draft` relations in doc.meta.json & doc_relations."""
    return materialize_draft_relations(root)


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

    conn, _ = _open_readonly_db(root)
    try:
        existing_targets.update(
            row[0]
            for row in conn.execute(
                "SELECT target_doc_id FROM doc_relations WHERE source_doc_id = ? AND origin != 'metadata'",
                (doc_id,),
            )
        )
        doc_rows = {
            r["doc_id"]: dict(r)
            for r in conn.execute(
                "SELECT doc_id, path, title, category, scenario, status FROM docs_meta WHERE status != 'deprecated'"
            ).fetchall()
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
                conn,
                doc_text=doc_text,
                doc_rows=doc_rows,
                existing_targets=existing_targets,
            ).items():
                _add_cand(tid, "references", score, reason)
        else:
            for tid, (rel_type, score, reason) in _collect_code_to_doc_matches(
                conn,
                root=root,
                doc_id=doc_id,
                doc_rows=doc_rows,
                existing_targets=existing_targets,
            ).items():
                _add_cand(tid, rel_type, score, reason)

        for tid, (rel_type, score, reason) in _collect_shared_entity_matches(
            conn,
            doc_id=doc_id,
            cur_cat=cur_cat,
            doc_rows=doc_rows,
            existing_targets=existing_targets,
        ).items():
            _add_cand(tid, rel_type, score, reason)

        ranked = sorted(candidates.values(), key=lambda c: (-c["score"], c["target_doc_id"]))
        return ranked[:limit]
    finally:
        conn.close()
