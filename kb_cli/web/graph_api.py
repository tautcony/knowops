"""Relationship and CodeGraph visualization API.

Aggregates graph_edges and code_edges into one renderable graph view.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request

from kb_cli.core.db import chunked, index_db_file
from kb_cli.core.envelope import KBError
from kb_cli.core.pipeline.sources import compute_degraded_sources
from kb_cli.core.search.knowledge_graph import (
    build_graph_view,
    edge_reviews_warning,
    get_unresolved_references,
    query_edges,
    query_paths,
)
from kb_cli.core.search.query import _open_readonly_db, resolve_include_needs_review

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
    effective_state: str = "active",
    include_unresolved: bool = False,
    include_deprecated: bool = False,
) -> dict[str, Any]:
    """Query unified knowledge edges and preserve evidence provenance."""
    root = _root(request)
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
            effective_state=effective_state,
            include_deprecated=include_deprecated,
        )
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
    include_deprecated: bool = False,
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
            include_deprecated=include_deprecated,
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
    """Assemble the graph visualization payload via core ``build_graph_view``."""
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
        payload = build_graph_view(
            conn,
            scope=scope,
            query=query,
            category=category,
            scenario=scenario,
            tags=tags,
            relation_types=relation_types,
            edge_types=edge_types,
            symbol_kinds=symbol_kinds,
            repo_id=repo_id,
            lang=lang,
            include_needs_review=include_nr,
            limit=limit,
        )
        payload["generation_id"] = generation_id
        return payload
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
