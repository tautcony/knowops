"""Relationship and CodeGraph visualization API.

Aggregates two independent edge sources into one renderable graph:

- ``doc_relations``: metadata and Markdown-derived document-to-document relations.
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

from kb_cli.core.config import load_config
from kb_cli.core.db import chunked, index_db_file
from kb_cli.core.envelope import KBError
from kb_cli.core.lock import workspace_lock
from kb_cli.core.search.query import _open_readonly_db, resolve_include_needs_review
from kb_cli.web.relations import relation_provenance
from kb_cli.core.search.knowledge_graph import (
    canonical_origin,
    canonicalize_origins,
    edge_reviews_warning,
    graph_projection_is_pending,
    get_unresolved_references,
    query_edges,
    query_paths,
    read_edge_reviews,
    stable_edge_id,
    stable_node_edge_id,
)
from kb_cli.core.pipeline.sources import compute_degraded_sources

router = APIRouter(prefix="/api", tags=["graph"])


@router.get("/knowledge/edges")
def api_knowledge_edges(
    request: Request,
    node_id: str | None = None,
    direction: str = "both",
    predicate: str | None = None,
    origin: str | None = None,
    actor_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    review_state: str | None = None,
    effective_state: str = "active",
    include_unresolved: bool = False,
) -> dict[str, Any]:
    """Query unified knowledge edges and preserve evidence provenance."""
    root = _root(request)
    allow_draft_unlock = (load_config(root).get("graph") or {}).get("allow_draft_unlock", True) is not False
    conn, _generation_id = _open_readonly_db(root)
    try:
        data = query_edges(
            conn,
            node_id=node_id,
            direction=direction,
            predicates=_split_csv(predicate),
            origins=_split_csv(origin),
            actor_id=actor_id,
            since=since,
            until=until,
            review_state=review_state,
            effective_state=effective_state,
        )
        data["allow_draft_unlock"] = allow_draft_unlock
        data["degraded_sources"] = compute_degraded_sources(root)
        node_row = conn.execute(
            "SELECT node_type, content_revision, content_json FROM graph_nodes WHERE node_id = ?",
            (node_id,),
        ).fetchone() if node_id else None
        data["node_version"] = (
            {
                "node_id": node_id,
                "node_type": node_row["node_type"],
                "content_revision": node_row["content_revision"],
                "content": json.loads(node_row["content_json"]),
            }
            if node_row
            else None
        )
        if include_unresolved:
            data["unresolved_references"] = get_unresolved_references(conn)
        source_revisions = _source_document_revisions(root, conn, data["edges"])
        for edge in data["edges"]:
            edge["source_revision"] = source_revisions.get(edge["source_node_id"])
        data["warnings"] = _review_warnings(conn)
        return data
    finally:
        conn.close()


@router.get("/knowledge/paths")
def api_knowledge_paths(
    request: Request,
    start_node_id: str = Query(..., min_length=3),
    predicate: str | None = None,
    origin: str | None = None,
    direction: str = "out",
    max_depth: int = 3,
    budget: int = 500,
) -> dict[str, Any]:
    root = _root(request)
    conn, _generation_id = _open_readonly_db(root)
    try:
        data = query_paths(
            conn,
            start_node_id=start_node_id,
            predicates=_split_csv(predicate),
            origins=_split_csv(origin),
            direction=direction,
            max_depth=max_depth,
            budget=budget,
        )
        data["degraded_sources"] = compute_degraded_sources(root)
        data["warnings"] = _review_warnings(conn)
        return data
    finally:
        conn.close()

DEFAULT_LIMIT = 240
MAX_LIMIT = 1200
VALID_SCOPES = ("docs", "code", "all")


def _root(request: Request) -> Path:
    return Path(request.app.state.workspace_root)


def _review_warnings(conn: sqlite3.Connection) -> list[str]:
    warning = edge_reviews_warning(conn)
    return [warning] if warning else []


def _source_document_revisions(
    root: Path,
    conn: sqlite3.Connection,
    edges: list[dict[str, Any]],
) -> dict[str, int]:
    """Read the on-disk revision of every document that sources one of ``edges``.

    A client that only loaded the target node still needs the source document's
    revision for ``POST /api/knowledge/edges``, which compares against the file.
    The projected revision is not enough: a write whose index refresh failed leaves
    the projection behind the file.
    """
    doc_ids = sorted({edge["source_node_id"][4:] for edge in edges if edge["source_node_id"].startswith("doc:")})
    if not doc_ids:
        return {}
    paths: dict[str, str] = {}
    for batch in chunked(doc_ids):
        placeholders = ",".join("?" for _ in batch)
        paths.update(
            (row["doc_id"], row["path"])
            for row in conn.execute(f"SELECT doc_id, path FROM docs_meta WHERE doc_id IN ({placeholders})", list(batch))
        )
    revisions: dict[str, int] = {}
    for doc_id, rel_path in paths.items():
        try:
            meta = json.loads((root / str(rel_path) / "doc.meta.json").read_text(encoding="utf-8"))
            revisions[f"doc:{doc_id}"] = int((meta.get("governance") or {}).get("revision", 1))
        except (OSError, ValueError, TypeError):
            continue
    return revisions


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
    *,
    projection_pending: bool = False,
    reviews: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not doc_ids:
        return []
    edges: list[dict[str, Any]] = []
    rows = conn.execute(
        """
        SELECT r.source_doc_id, r.target_doc_id, r.relation_type, r.note, r.status, r.origin,
               ge.edge_id, ge.review_state, ge.resolution_state, ge.origins_json, ge.effective_state, ge.edge_json
        FROM doc_relations r
        LEFT JOIN graph_edges ge ON ge.source_node_id = ('doc:' || r.source_doc_id)
          AND ge.target_node_id = ('doc:' || r.target_doc_id) AND ge.predicate = r.relation_type
        """
    ).fetchall()
    for row in rows:
        source_id = row["source_doc_id"]
        target_id = row["target_doc_id"]
        if source_id not in doc_ids or target_id not in doc_ids:
            continue
        if relation_types and row["relation_type"] not in relation_types:
            continue
        edge_id = row["edge_id"] or stable_edge_id(str(source_id), str(row["relation_type"]), str(target_id))
        decision = (reviews or {}).get(edge_id) if projection_pending else None
        stored_edge = json.loads(row["edge_json"]) if row["edge_json"] else {}
        if projection_pending:
            stored_status = str(row["status"] or "")
            review_state = str((decision or {}).get("review_state") or ("confirmed" if stored_status == "confirmed" else "draft"))
            resolution = "resolved"
        else:
            review_state = row["review_state"] or "draft"
            resolution = row["resolution_state"] or row["status"]
        effective_state = "rejected" if review_state == "rejected" else "active" if resolution == "resolved" else "needs_review"
        if not projection_pending:
            effective_state = row["effective_state"] or effective_state
        if effective_state == "rejected":
            continue
        edges.append(
            {
                "id": f"rel:{source_id}:{row['relation_type']}:{target_id}",
                "source": f"doc:{source_id}",
                "target": f"doc:{target_id}",
                "type": row["relation_type"],
                "scope": "doc",
                "status": "confirmed" if review_state == "confirmed" else "draft",
                "resolution": resolution,
                "review_state": review_state,
                "effective_state": effective_state,
                "origins": canonicalize_origins(_loads_list(row["origins_json"]) or ([row["origin"]] if projection_pending else [])),
                "edge_id": edge_id,
                "weight": 1,
                "note": row["note"],
                "actor": (decision or stored_edge).get("actor"),
                "reason": (decision or stored_edge).get("reason"),
                **relation_provenance(canonical_origin(str(row["origin"]))),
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
          AND NOT EXISTS (
            SELECT 1 FROM graph_edges ge
            WHERE ge.source_node_id = ('sym:' || code_edges.source_symbol_id)
              AND ge.target_node_id = ('sym:' || code_edges.target_symbol_id)
              AND ge.predicate = code_edges.edge_type
              AND ge.effective_state = 'rejected'
          )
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
                "status": "draft",
                "resolution": "resolved",
                "weight": int(row["weight"]),
                **relation_provenance("codegraph"),
            }
        )
    return edges


def _declare_edges(
    conn: sqlite3.Connection,
    symbol_nodes: list[dict[str, Any]],
    doc_ids: set[str],
    *,
    projection_pending: bool = False,
    reviews: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    candidates: list[tuple[str, str, dict[str, Any]]] = []
    for node in symbol_nodes:
        doc_id = node["meta"].get("doc_id")
        if doc_id and doc_id in doc_ids:
            edge_id = stable_node_edge_id(f"doc:{doc_id}", "declares", node["id"])
            candidates.append((edge_id, str(doc_id), node))

    projected: dict[str, sqlite3.Row] = {}
    if not projection_pending:
        for batch in chunked([edge_id for edge_id, _, _ in candidates]):
            placeholders = ",".join("?" for _ in batch)
            projected.update(
                (row["edge_id"], row)
                for row in conn.execute(
                    f"SELECT edge_id, review_state, effective_state FROM graph_edges WHERE edge_id IN ({placeholders})",
                    list(batch),
                ).fetchall()
            )

    edges: list[dict[str, Any]] = []
    for edge_id, doc_id, node in candidates:
        decision = (reviews or {}).get(edge_id) if projection_pending else None
        row = projected.get(edge_id)
        review_state = str((decision or {}).get("review_state") or (row["review_state"] if row else "draft"))
        effective_state = str(
            ("rejected" if review_state == "rejected" else "active")
            if projection_pending
            else (row["effective_state"] if row else "active")
        )
        if effective_state == "rejected":
            continue
        edges.append(
            {
                "id": f"declares:{doc_id}:{node['meta']['symbol_id']}",
                "edge_id": edge_id,
                "source": f"doc:{doc_id}",
                "target": node["id"],
                "type": "declares",
                "scope": "code",
                "status": "confirmed" if review_state == "confirmed" else "draft",
                "review_state": review_state,
                "effective_state": effective_state,
                "resolution": "resolved",
                "weight": 1,
                "reason": (decision or {}).get("reason"),
                **relation_provenance("codegraph"),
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
        projection_pending = graph_projection_is_pending(conn)
        pending_reviews: dict[str, dict[str, Any]] = {}
        pending_warning: str | None = None
        if projection_pending:
            with workspace_lock(root):
                pending_reviews, pending_warning = read_edge_reviews(root)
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
        edges.extend(
            _doc_edges(
                conn,
                doc_ids,
                set(relation_types or []),
                projection_pending=projection_pending,
                reviews=pending_reviews,
            )
        )
        edges.extend(_code_edges(conn, symbol_ids, set(edge_types or [])))
        edges.extend(
            _declare_edges(
                conn,
                symbol_nodes,
                doc_ids,
                projection_pending=projection_pending,
                reviews=pending_reviews,
            )
        )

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
            "warnings": [*_review_warnings(conn), *([pending_warning] if pending_warning else [])],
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
