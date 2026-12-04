"""Structured CodeGraph query engine (symbol, callers, callees, refs, tables, config)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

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
