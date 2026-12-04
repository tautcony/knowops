"""Relationship and CodeGraph visualization API.

Aggregates two independent edge sources into one renderable graph:

- ``doc_relations``: curated / rule derived document-to-document relations.
- ``code_edges``: resolved symbol-to-symbol CodeGraph edges.

Symbols are attached to their owning document with a derived ``declares`` edge so the
page can show one connected picture instead of two disjoint ones.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request

from kb_cli.core.db import index_db_file
from kb_cli.core.envelope import KBError
from kb_cli.core.search.query import _open_readonly_db, resolve_include_needs_review

router = APIRouter(prefix="/api", tags=["graph"])

DEFAULT_LIMIT = 240
MAX_LIMIT = 1200
VALID_SCOPES = ("docs", "code", "all")


def _root(request: Request) -> Path:
    return Path(request.app.state.workspace_root)


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _loads_list(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in data] if isinstance(data, list) else []


def _doc_nodes(
    conn: sqlite3.Connection,
    *,
    include_needs_review: bool,
    category: str | None,
    scenario: str | None,
    tags: list[str],
    query: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    where = ["d.status != 'deprecated'"]
    params: list[Any] = []
    if not include_needs_review:
        where.append("COALESCE(d.update_state, 'synced') != 'needs_review'")
    if category:
        where.append("d.category = ?")
        params.append(category)
    if scenario:
        where.append("d.scenario = ?")
        params.append(scenario)
    if tags:
        placeholders = ",".join("?" for _ in tags)
        where.append(
            "d.doc_id IN (SELECT doc_id FROM doc_tags WHERE tag_lower IN ("
            f"{placeholders}) GROUP BY doc_id HAVING COUNT(DISTINCT tag_lower) = ?)"
        )
        params.extend(tag.lower() for tag in tags)
        params.append(len({tag.lower() for tag in tags}))
    if query:
        like = f"%{query.lower()}%"
        where.append("(LOWER(d.title) LIKE ? OR LOWER(d.doc_id) LIKE ? OR LOWER(d.summary) LIKE ?)")
        params.extend([like, like, like])

    sql = f"""
        SELECT d.doc_id, d.title, d.category, d.scenario, d.status, d.update_state,
               d.tags_json, d.summary, d.path, d.owner, d.updated_at,
               COUNT(*) OVER () AS total_count,
               (SELECT COUNT(*) FROM doc_relations r
                 WHERE r.source_doc_id = d.doc_id OR r.target_doc_id = d.doc_id) AS rel_degree
        FROM docs_meta d
        WHERE {' AND '.join(where)}
        ORDER BY rel_degree DESC, d.updated_at DESC, d.doc_id
        LIMIT ?
    """
    rows = conn.execute(sql, [*params, limit]).fetchall()
    total = int(rows[0]["total_count"]) if rows else 0
    nodes = [
        {
            "id": f"doc:{row['doc_id']}",
            "kind": "doc",
            "label": row["title"] or row["doc_id"],
            "group": row["category"],
            "degree": 0,
            "meta": {
                "doc_id": row["doc_id"],
                "title": row["title"],
                "category": row["category"],
                "scenario": row["scenario"],
                "status": row["status"],
                "update_state": row["update_state"],
                "tags": _loads_list(row["tags_json"]),
                "summary": row["summary"],
                "path": row["path"],
                "owner": row["owner"],
                "updated_at": row["updated_at"],
            },
        }
        for row in rows
    ]
    return nodes, total


def _symbol_nodes(
    conn: sqlite3.Connection,
    *,
    include_needs_review: bool,
    repo_id: str | None,
    lang: str | None,
    kinds: list[str],
    query: str | None,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    where = ["1 = 1"]
    params: list[Any] = []
    if not include_needs_review:
        where.append("(s.doc_id IS NULL OR COALESCE(d.update_state, 'synced') != 'needs_review')")
    if repo_id:
        where.append("s.repo_id = ?")
        params.append(repo_id)
    if lang:
        where.append("s.lang = ?")
        params.append(lang)
    if kinds:
        placeholders = ",".join("?" for _ in kinds)
        where.append(f"s.kind IN ({placeholders})")
        params.extend(kinds)
    if query:
        like = f"%{query.lower()}%"
        where.append("(LOWER(s.name) LIKE ? OR LOWER(s.qualified_name) LIKE ? OR LOWER(s.file_path) LIKE ?)")
        params.extend([like, like, like])

    sql = f"""
        SELECT s.symbol_id, s.doc_id, s.repo_id, s.lang, s.kind, s.name,
               s.qualified_name, s.file_path, s.start_line, s.end_line,
               COUNT(*) OVER () AS total_count,
               (SELECT COUNT(*) FROM code_edges e
                 WHERE e.source_symbol_id = s.symbol_id OR e.target_symbol_id = s.symbol_id) AS rel_degree
        FROM code_symbols s
        LEFT JOIN docs_meta d ON d.doc_id = s.doc_id
        WHERE {' AND '.join(where)}
        ORDER BY rel_degree DESC, s.qualified_name, s.symbol_id
        LIMIT ?
    """
    rows = conn.execute(sql, [*params, limit]).fetchall()
    total = int(rows[0]["total_count"]) if rows else 0
    nodes = [
        {
            "id": f"sym:{row['symbol_id']}",
            "kind": "symbol",
            "label": row["name"] or row["qualified_name"],
            "group": row["kind"],
            "degree": 0,
            "meta": {
                "symbol_id": row["symbol_id"],
                "doc_id": row["doc_id"],
                "repo_id": row["repo_id"],
                "lang": row["lang"],
                "kind": row["kind"],
                "name": row["name"],
                "qualified_name": row["qualified_name"],
                "file_path": row["file_path"],
                "start_line": row["start_line"],
                "end_line": row["end_line"],
            },
        }
        for row in rows
    ]
    return nodes, total


def _trim_nodes(
    doc_nodes: list[dict[str, Any]],
    symbol_nodes: list[dict[str, Any]],
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    total = len(doc_nodes) + len(symbol_nodes)
    if total <= limit:
        return doc_nodes, symbol_nodes, False

    # Keep a population-proportional mix so a symbol-heavy workspace still shows docs.
    doc_quota = int(round(limit * len(doc_nodes) / total)) if total else 0
    if doc_nodes:
        doc_quota = max(1, doc_quota)
    doc_quota = min(doc_quota, len(doc_nodes))
    symbol_quota = limit - doc_quota
    if symbol_quota > len(symbol_nodes):
        doc_quota = min(len(doc_nodes), doc_quota + symbol_quota - len(symbol_nodes))
        symbol_quota = len(symbol_nodes)
    return doc_nodes[:doc_quota], symbol_nodes[:symbol_quota], True


def _doc_edges(
    conn: sqlite3.Connection,
    doc_ids: set[str],
    relation_types: set[str],
) -> list[dict[str, Any]]:
    if not doc_ids:
        return []
    edges: list[dict[str, Any]] = []
    rows = conn.execute(
        """
        SELECT source_doc_id, target_doc_id, relation_type, note,
               COALESCE(status, 'confirmed') AS status
        FROM doc_relations
        """
    ).fetchall()
    for row in rows:
        source_id = row["source_doc_id"]
        target_id = row["target_doc_id"]
        if source_id not in doc_ids or target_id not in doc_ids:
            continue
        if relation_types and row["relation_type"] not in relation_types:
            continue
        edges.append(
            {
                "id": f"rel:{source_id}:{row['relation_type']}:{target_id}",
                "source": f"doc:{source_id}",
                "target": f"doc:{target_id}",
                "type": row["relation_type"],
                "scope": "doc",
                "status": row["status"],
                "weight": 1,
                "note": row["note"],
            }
        )
    return edges


def _code_edges(
    conn: sqlite3.Connection,
    symbol_ids: set[str],
    edge_types: set[str],
) -> list[dict[str, Any]]:
    if not symbol_ids:
        return []
    edges: list[dict[str, Any]] = []
    rows = conn.execute(
        """
        SELECT source_symbol_id, target_symbol_id, edge_type, COUNT(*) AS weight
        FROM code_edges
        WHERE resolution_status = 'resolved'
          AND target_symbol_id IS NOT NULL
          AND target_symbol_id != ''
        GROUP BY source_symbol_id, target_symbol_id, edge_type
        """
    ).fetchall()
    for row in rows:
        source_id = row["source_symbol_id"]
        target_id = row["target_symbol_id"]
        if source_id not in symbol_ids or target_id not in symbol_ids:
            continue
        if edge_types and row["edge_type"] not in edge_types:
            continue
        edges.append(
            {
                "id": f"code:{source_id}:{row['edge_type']}:{target_id}",
                "source": f"sym:{source_id}",
                "target": f"sym:{target_id}",
                "type": row["edge_type"],
                "scope": "code",
                "status": "resolved",
                "weight": int(row["weight"]),
            }
        )
    return edges


def _declare_edges(
    symbol_nodes: list[dict[str, Any]],
    doc_ids: set[str],
) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    for node in symbol_nodes:
        doc_id = node["meta"].get("doc_id")
        if not doc_id or doc_id not in doc_ids:
            continue
        edges.append(
            {
                "id": f"declares:{doc_id}:{node['meta']['symbol_id']}",
                "source": f"doc:{doc_id}",
                "target": node["id"],
                "type": "declares",
                "scope": "code",
                "status": "derived",
                "weight": 1,
            }
        )
    return edges


def _facets(conn: sqlite3.Connection) -> dict[str, Any]:
    def column(sql: str) -> list[str]:
        return [str(row[0]) for row in conn.execute(sql).fetchall() if row[0]]

    return {
        "categories": column("SELECT DISTINCT category FROM docs_meta ORDER BY category"),
        "scenarios": column("SELECT DISTINCT scenario FROM docs_meta ORDER BY scenario"),
        "relation_types": column("SELECT DISTINCT relation_type FROM doc_relations ORDER BY relation_type"),
        "symbol_kinds": column("SELECT DISTINCT kind FROM code_symbols ORDER BY kind"),
        "langs": column("SELECT DISTINCT lang FROM code_symbols ORDER BY lang"),
        "repos": column("SELECT DISTINCT repo_id FROM code_symbols ORDER BY repo_id"),
        "tags": [
            str(row[0])
            for row in conn.execute(
                "SELECT tag FROM doc_tags GROUP BY tag_lower ORDER BY COUNT(*) DESC, tag LIMIT 80"
            ).fetchall()
        ],
    }


def build_graph(
    root: Path,
    *,
    scope: str = "all",
    query: str | None = None,
    category: str | None = None,
    scenario: str | None = None,
    tags: list[str] | None = None,
    relation_types: list[str] | None = None,
    edge_types: list[str] | None = None,
    symbol_kinds: list[str] | None = None,
    repo_id: str | None = None,
    lang: str | None = None,
    include_needs_review: bool | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    if scope not in VALID_SCOPES:
        raise KBError(
            code="INVALID_SCOPE",
            message=f"Invalid scope '{scope}'. Must be one of {VALID_SCOPES}.",
        )
    limit = max(20, min(int(limit), MAX_LIMIT))

    if not index_db_file(root).is_file():
        return {
            "index_ready": False,
            "codegraph_ready": False,
            "scope": scope,
            "limit": limit,
            "truncated": False,
            "generation_id": None,
            "stats": {
                "node_count": 0,
                "edge_count": 0,
                "doc_nodes": 0,
                "symbol_nodes": 0,
                "doc_edges": 0,
                "code_edges": 0,
                "isolated_nodes": 0,
                "total_doc_candidates": 0,
                "total_symbol_candidates": 0,
                "total_nodes": 0,
            },
            "facets": {},
            "nodes": [],
            "edges": [],
        }

    include_nr = resolve_include_needs_review(root, include_needs_review)
    conn, generation_id = _open_readonly_db(root)
    try:
        doc_nodes: list[dict[str, Any]] = []
        symbol_nodes: list[dict[str, Any]] = []
        doc_total = 0
        symbol_total = 0
        if scope in ("docs", "all"):
            doc_nodes, doc_total = _doc_nodes(
                conn,
                include_needs_review=include_nr,
                category=category,
                scenario=scenario,
                tags=tags or [],
                query=query,
                limit=limit,
            )
        if scope in ("code", "all"):
            symbol_nodes, symbol_total = _symbol_nodes(
                conn,
                include_needs_review=include_nr,
                repo_id=repo_id,
                lang=lang,
                kinds=symbol_kinds or [],
                query=query,
                limit=limit,
            )

        doc_nodes, symbol_nodes, truncated = _trim_nodes(doc_nodes, symbol_nodes, limit)
        doc_ids = {node["meta"]["doc_id"] for node in doc_nodes}
        symbol_ids = {node["meta"]["symbol_id"] for node in symbol_nodes}

        edges: list[dict[str, Any]] = []
        edges.extend(_doc_edges(conn, doc_ids, set(relation_types or [])))
        edges.extend(_code_edges(conn, symbol_ids, set(edge_types or [])))
        edges.extend(_declare_edges(symbol_nodes, doc_ids))

        nodes = doc_nodes + symbol_nodes
        degrees = Counter()
        for edge in edges:
            degrees[edge["source"]] += 1
            degrees[edge["target"]] += 1
        for node in nodes:
            node["degree"] = degrees.get(node["id"], 0)

        facets = _facets(conn)
        codegraph_ready = bool(conn.execute("SELECT 1 FROM code_symbols LIMIT 1").fetchone())
        stats = {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "doc_nodes": len(doc_nodes),
            "symbol_nodes": len(symbol_nodes),
            "doc_edges": sum(1 for edge in edges if edge["scope"] == "doc"),
            "code_edges": sum(1 for edge in edges if edge["scope"] == "code"),
            "isolated_nodes": sum(1 for node in nodes if node["degree"] == 0),
            "total_doc_candidates": doc_total,
            "total_symbol_candidates": symbol_total,
            "total_nodes": doc_total + symbol_total,
        }
        return {
            "index_ready": True,
            "codegraph_ready": codegraph_ready,
            "scope": scope,
            "limit": limit,
            "truncated": truncated,
            "generation_id": generation_id,
            "stats": stats,
            "facets": facets,
            "nodes": nodes,
            "edges": edges,
        }
    finally:
        conn.close()


@router.get("/graph")
def api_graph(
    request: Request,
    scope: str = "all",
    q: str | None = None,
    category: str | None = None,
    scenario: str | None = None,
    tags: str | None = None,
    relation_types: str | None = None,
    edge_types: str | None = None,
    symbol_kinds: str | None = None,
    repo_id: str | None = None,
    lang: str | None = None,
    include_needs_review: bool | None = None,
    limit: int = Query(default=DEFAULT_LIMIT, ge=20, le=MAX_LIMIT),
) -> dict[str, Any]:
    root = _root(request)
    return build_graph(
        root,
        scope=scope,
        query=(q or "").strip() or None,
        category=category,
        scenario=scenario,
        tags=_split_csv(tags),
        relation_types=_split_csv(relation_types),
        edge_types=_split_csv(edge_types),
        symbol_kinds=_split_csv(symbol_kinds),
        repo_id=repo_id,
        lang=lang,
        include_needs_review=include_needs_review,
        limit=limit,
    )
