"""Unified SQLite knowledge graph projection and query engine."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.extraction.state import strip_extraction_section
from kb_cli.core.search.markdown_links import markdown_link_locations


def _stable_id(prefix: str, *parts: str) -> str:
    raw = "\0".join(parts).encode("utf-8")
    return f"{prefix}_{hashlib.sha256(raw).hexdigest()[:32]}"


def stable_edge_id(source_doc_id: str, predicate: str, target_doc_id: str) -> str:
    return stable_node_edge_id(f"doc:{source_doc_id}", predicate, f"doc:{target_doc_id}")


def stable_node_edge_id(source_node_id: str, predicate: str, target_node_id: str) -> str:
    return _stable_id("edge", source_node_id, predicate, target_node_id)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _reviews_path(root: Path) -> Path:
    return root / ".kb-cli" / "edge-reviews.json"


def load_edge_reviews(root: Path) -> dict[str, dict[str, Any]]:
    path = _reviews_path(root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_edge_reviews(root: Path, reviews: dict[str, dict[str, Any]]) -> None:
    path = _reviews_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(reviews, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def save_edge_review(
    root: Path,
    edge_id: str,
    *,
    review_state: str,
    actor: dict[str, str],
    reason: str | None = None,
) -> dict[str, Any]:
    """Persist an explicit review or rejection decision for a graph edge."""
    reviews = load_edge_reviews(root)
    entry = {
        "review_state": review_state,
        "actor": actor,
        "reason": reason,
        "updated_at": utc_now_iso(),
    }
    reviews[edge_id] = entry
    _write_edge_reviews(root, reviews)
    return entry


def clear_edge_review(root: Path, edge_id: str) -> None:
    """Remove any stored review/reject override for an edge."""
    reviews = load_edge_reviews(root)
    if edge_id in reviews:
        reviews.pop(edge_id, None)
        _write_edge_reviews(root, reviews)


def _resolve_markdown_targets(conn: sqlite3.Connection) -> dict[tuple[str, str], str | None]:
    paths: dict[tuple[str, str], str | None] = {}
    active = {str(row[0]) for row in conn.execute("SELECT doc_id FROM docs_meta WHERE status != 'deprecated'")}
    for doc_id, source_id, source_path in conn.execute(
        "SELECT doc_id, source_id, source_file_path FROM docs_meta WHERE source_file_path IS NOT NULL"
    ):
        key = (str(source_id), str(source_path))
        paths[key] = None if key in paths else str(doc_id)
    result: dict[tuple[str, str], str | None] = {}
    for doc_id, source_id, destinations in conn.execute(
        "SELECT doc_id, source_id, markdown_links_json FROM docs_meta WHERE status != 'deprecated'"
    ):
        for target in json.loads(destinations or "[]"):
            target_id = target.removeprefix("/docs/") if target.startswith("/docs/") else paths.get((str(source_id), target))
            if target.startswith("/docs/") and target_id not in active:
                target_id = None
            if target_id and target_id != doc_id:
                result[(str(doc_id), str(target))] = str(target_id)
    return result


def project_graph_in_tx(conn: sqlite3.Connection, root: Path) -> None:
    """Rebuild the unified graph projection inside the active index transaction."""
    nodes: dict[str, dict[str, Any]] = {}
    doc_cache: dict[str, tuple[Any, Any, Any, Any, str]] = {}

    for row in conn.execute(
        "SELECT doc_id, title, path, revision, content_hash, status, source_file_path, updated_at FROM docs_meta"
    ):
        doc_id = str(row["doc_id"])
        node_id = f"doc:{doc_id}"
        nodes[node_id] = {
            "node_id": node_id,
            "node_type": "document",
            "content_revision": str(row["revision"]),
            "content": {
                "title": row["title"],
                "path": row["path"],
                "content_hash": row["content_hash"],
                "status": row["status"],
                "updated_at": row["updated_at"],
            },
        }
        if row["status"] != "deprecated":
            body_path = root / str(row["path"]) / "doc.md"
            if body_path.is_file():
                base_body, _ = strip_extraction_section(body_path.read_text(encoding="utf-8"))
                doc_cache[doc_id] = (row["revision"], row["content_hash"], row["source_file_path"], row["updated_at"], base_body)

    def add_node(node_id: str, node_type: str, content_revision: str | None, content: dict[str, Any]) -> None:
        nodes[node_id] = {
            "node_id": node_id,
            "node_type": node_type,
            "content_revision": content_revision,
            "content": content,
        }

    supports: dict[str, dict[str, Any]] = {}
    unresolved: list[dict[str, Any]] = []

    def add_evidence(source_node: str, predicate: str, target_node: str, *, evidence_id: str, detail: dict[str, Any]) -> None:
        edge_id = stable_node_edge_id(source_node, predicate, target_node)
        edge = supports.setdefault(
            edge_id,
            {
                "edge_id": edge_id,
                "source_node_id": source_node,
                "predicate": predicate,
                "target_node_id": target_node,
                "evidence": {},
            },
        )
        detail["evidence_id"] = evidence_id
        edge["evidence"][evidence_id] = detail

    # 1. Editorial relations from doc.meta.json (via doc_relations)
    for source, rel_type, target, note, status, origin in conn.execute(
        "SELECT source_doc_id, relation_type, target_doc_id, note, status, origin FROM doc_relations"
    ):
        if origin == "markdown":
            continue
        source_id, target_id = f"doc:{source}", f"doc:{target}"
        if source_id not in nodes or target_id not in nodes:
            unresolved.append(
                {
                    "source_node_id": source_id,
                    "predicate": str(rel_type),
                    "target_node_id": target_id,
                    "origin": str(origin),
                    "locator": {"doc_id": str(source), "target_doc_id": str(target)},
                    "resolution": "unresolved",
                }
            )
            continue
        evidence_id = _stable_id("ev", "metadata", str(source), str(rel_type), str(target))
        doc_updated = (doc_cache.get(str(source)) or (None, None, None, None, ""))[3]
        add_evidence(
            source_id,
            str(rel_type),
            target_id,
            evidence_id=evidence_id,
            detail={
                "origin": "editorial" if origin == "metadata" else str(origin),
                "producer": "doc.meta.json",
                "source_revision": nodes[source_id]["content_revision"],
                "locator": {"kind": "metadata_relation", "doc_id": str(source), "target_doc_id": str(target)},
                "note": note,
                "resolution": "resolved",
                "review_state": str(status),
                "recorded_at": doc_updated,
            },
        )

    # 2. Markdown body links (retaining each occurrence's line anchor)
    target_lookup = _resolve_markdown_targets(conn)
    occurrence_counts: dict[tuple[str, str, int], int] = {}
    for source, (doc_rev, doc_hash, source_file, doc_updated, base_md) in doc_cache.items():
        for item in markdown_link_locations(base_md, str(source_file or "")):
            key = (source, str(item["target"]), int(item["line"]))
            seen = occurrence_counts.get(key, 0)
            occurrence_counts[key] = seen + 1
            target_path = {**item, "occurrence": seen}
            target = target_lookup.get((source, str(target_path["target"])))
            if not target:
                unresolved.append({"source_node_id": f"doc:{source}", "target": target_path, "resolution": "unresolved"})
                continue
            evidence_id = _stable_id("ev", "markdown", source, str(target_path["target"]), str(target_path["line"]), str(seen))
            add_evidence(
                f"doc:{source}",
                "references",
                f"doc:{target}",
                evidence_id=evidence_id,
                detail={
                    "origin": "markdown",
                    "producer": "markdown-link-parser",
                    "source_revision": str(doc_hash or doc_rev),
                    "locator": {"doc_id": source, "path": source_file, **target_path},
                    "resolution": "resolved",
                    "review_state": "draft",
                    "recorded_at": doc_updated,
                },
            )

    # 3. CodeGraph symbols, declarations, call sites, and table targets
    for row in conn.execute(
        "SELECT symbol_id,doc_id,repo_id,commit_sha,file_path,lang,kind,name,qualified_name,signature,start_line,end_line FROM code_symbols"
    ):
        sid = f"sym:{row['symbol_id']}"
        add_node(
            sid,
            "code_symbol",
            str(row["commit_sha"]),
            {
                "symbol_id": row["symbol_id"],
                "repo_id": row["repo_id"],
                "commit_sha": row["commit_sha"],
                "file_path": row["file_path"],
                "lang": row["lang"],
                "kind": row["kind"],
                "name": row["name"],
                "qualified_name": row["qualified_name"],
                "signature": row["signature"],
                "start_line": row["start_line"],
                "end_line": row["end_line"],
            },
        )
        if row["doc_id"] and f"doc:{row['doc_id']}" in nodes:
            add_evidence(
                f"doc:{row['doc_id']}",
                "declares",
                sid,
                evidence_id=_stable_id("ev", "declares", str(row["symbol_id"]), str(row["commit_sha"])),
                detail={
                    "origin": "codegraph",
                    "producer": "symbol-parser",
                    "source_revision": str(row["commit_sha"]),
                    "locator": {"file_path": row["file_path"], "start_line": row["start_line"], "end_line": row["end_line"]},
                    "resolution": "resolved",
                    "review_state": "draft",
                },
            )

    for row in conn.execute(
        "SELECT e.source_symbol_id,e.edge_type,e.target_symbol_id,e.target_name,e.resolution_status,e.commit_sha,e.file_path,e.line_no,e.col_no,s.repo_id FROM code_edges e JOIN code_symbols s ON s.symbol_id=e.source_symbol_id"
    ):
        source_node = f"sym:{row['source_symbol_id']}"
        if row["target_symbol_id"]:
            target_node = f"sym:{row['target_symbol_id']}"
        elif row["edge_type"] in ("reads_table", "writes_table"):
            target_node = f"table:{row['repo_id']}:{row['target_name']}"
            add_node(target_node, "table", str(row["commit_sha"]), {"namespace": row["repo_id"], "name": row["target_name"]})
        else:
            unresolved.append(
                {
                    "source_node_id": source_node,
                    "predicate": row["edge_type"],
                    "target": row["target_name"],
                    "resolution": row["resolution_status"],
                }
            )
            continue
        add_evidence(
            source_node,
            str(row["edge_type"]),
            target_node,
            evidence_id=_stable_id(
                "ev",
                "codegraph",
                str(row["source_symbol_id"]),
                str(row["edge_type"]),
                str(row["target_name"]),
                str(row["commit_sha"]),
                str(row["file_path"]),
                str(row["line_no"]),
                str(row["col_no"]),
            ),
            detail={
                "origin": "codegraph",
                "producer": "symbol-edge-parser",
                "source_revision": str(row["commit_sha"]),
                "locator": {
                    "file_path": row["file_path"],
                    "line": row["line_no"],
                    "column": row["col_no"],
                    "target_name": row["target_name"],
                },
                "resolution": str(row["resolution_status"]),
                "review_state": "draft",
            },
        )

    # 4. Adopted extraction references (proposed candidates stay out of the graph)
    for row in conn.execute("SELECT doc_id,path FROM docs_meta"):
        meta_path = root / str(row["path"]) / "doc.meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        refs = ((meta.get("extraction") or {}).get("last_applied") or {}).get("references") or []
        for ref in refs:
            target = str(ref.get("doc_id") or "") if isinstance(ref, dict) else ""
            fingerprint = str(ref.get("base_fingerprint") or "") if isinstance(ref, dict) else ""
            if target and f"doc:{target}" in nodes:
                add_evidence(
                    f"doc:{row['doc_id']}",
                    "references",
                    f"doc:{target}",
                    evidence_id=_stable_id("ev", "extraction", str(row["doc_id"]), target, fingerprint),
                    detail={
                        "origin": "extraction",
                        "producer": "adopted-extraction",
                        "source_revision": fingerprint or None,
                        "locator": {"doc_id": str(row["doc_id"]), "target_doc_id": target},
                        "resolution": "resolved",
                        "review_state": "draft",
                    },
                )

    # 5. Typed metadata entities (source-scoped identity)
    for row in conn.execute(
        "SELECT d.doc_id,d.source_id,e.entity,e.entity_kind FROM doc_entities e JOIN docs_meta d ON d.doc_id=e.doc_id"
    ):
        if row["entity_kind"] not in {"table", "config_key", "error_code", "api"}:
            continue
        entity_node = f"entity:{row['entity_kind']}:{row['source_id']}:{row['entity']}"
        add_node(entity_node, str(row["entity_kind"]), None, {"namespace": row["source_id"], "name": row["entity"]})
        add_evidence(
            f"doc:{row['doc_id']}",
            "mentions",
            entity_node,
            evidence_id=_stable_id("ev", "entity", str(row["doc_id"]), str(row["entity_kind"]), str(row["entity"])),
            detail={
                "origin": "metadata_entity",
                "producer": "doc.meta.json",
                "source_revision": None,
                "locator": {"doc_id": str(row["doc_id"]), "entity": row["entity"]},
                "resolution": "resolved",
                "review_state": "draft",
            },
        )

    reviews = load_edge_reviews(root)
    conn.execute("DELETE FROM graph_nodes")
    conn.execute("DELETE FROM graph_edges")
    conn.execute("DELETE FROM graph_evidence")

    for node_id, node in nodes.items():
        conn.execute(
            "INSERT INTO graph_nodes(node_id,node_type,content_revision,content_json) VALUES(?,?,?,?)",
            (node_id, node["node_type"], node["content_revision"], _json(node["content"])),
        )

    for edge_id, edge in supports.items():
        evidence_map = dict(sorted(edge["evidence"].items()))
        evidence_list = list(evidence_map.values())
        review_override = reviews.get(edge_id) or {}
        resolutions = {item.get("resolution") for item in evidence_list}
        resolution_state = (
            "resolved"
            if "resolved" in resolutions
            else "ambiguous"
            if "ambiguous" in resolutions
            else "unresolved"
        )
        override_state = review_override.get("review_state")
        if override_state in {"confirmed", "rejected"}:
            review_state = str(override_state)
        elif any(item.get("origin") == "editorial" and item.get("review_state") == "confirmed" for item in evidence_list):
            review_state = "confirmed"
        else:
            review_state = "draft"

        effective_state = (
            "rejected"
            if review_state == "rejected"
            else "active"
            if resolution_state == "resolved"
            else "needs_review"
        )
        origins = sorted({str(item["origin"]) for item in evidence_list if item.get("origin")})
        timestamps = [str(item["recorded_at"]) for item in evidence_list if item.get("recorded_at")]
        if review_override.get("updated_at"):
            timestamps.append(str(review_override["updated_at"]))
        updated_at = max(timestamps) if timestamps else None
        editorial_note = next((item.get("note") for item in evidence_list if item.get("origin") == "editorial" and item.get("note")), None)
        edge_meta = {
            "edge_id": edge_id,
            "source_node_id": edge["source_node_id"],
            "predicate": edge["predicate"],
            "target_node_id": edge["target_node_id"],
            "resolution_state": resolution_state,
            "review_state": review_state,
            "effective_state": effective_state,
            "origins": origins,
            "updated_at": updated_at,
            "note": editorial_note,
            "actor": review_override.get("actor"),
            "reason": review_override.get("reason"),
        }
        conn.execute(
            """
            INSERT INTO graph_edges(
                edge_id,source_node_id,predicate,target_node_id,
                resolution_state,review_state,effective_state,origins_json,updated_at,edge_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                edge_id,
                edge["source_node_id"],
                edge["predicate"],
                edge["target_node_id"],
                resolution_state,
                review_state,
                effective_state,
                _json(origins),
                updated_at,
                _json(edge_meta),
            ),
        )
        for evidence_id, evidence in evidence_map.items():
            conn.execute(
                """
                INSERT INTO graph_evidence(
                    evidence_id,edge_id,origin,producer,source_revision,locator_json,evidence_json
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    evidence_id,
                    edge_id,
                    evidence["origin"],
                    evidence["producer"],
                    evidence["source_revision"],
                    _json(evidence["locator"]),
                    _json(evidence),
                ),
            )

    conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES('graph_unresolved_json',?)", (_json(unresolved),))


def get_unresolved_references(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    row = conn.execute("SELECT value FROM index_meta WHERE key='graph_unresolved_json'").fetchone()
    if not row:
        return []
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def query_edges(
    conn: sqlite3.Connection,
    *,
    node_id: str | None = None,
    direction: str = "both",
    predicates: list[str] | None = None,
    origins: list[str] | None = None,
    actor_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    review_state: str | None = None,
    effective_state: str = "active",
) -> dict[str, Any]:
    """Query projected graph edges and their supporting evidence."""
    where = []
    params: list[Any] = []
    if effective_state != "any":
        where.append("e.effective_state = ?")
        params.append(effective_state)
    if review_state:
        where.append("e.review_state = ?")
        params.append(review_state)
    if node_id:
        sides = []
        if direction in ("out", "both"):
            sides.append("e.source_node_id = ?")
        if direction in ("in", "both"):
            sides.append("e.target_node_id = ?")
        where.append("(" + " OR ".join(sides or ["0"]) + ")")
        params.extend([node_id] * len(sides))
    if predicates:
        where.append("e.predicate IN (" + ",".join("?" for _ in predicates) + ")")
        params.extend(predicates)
    if since:
        where.append("e.updated_at IS NOT NULL AND e.updated_at >= ?")
        params.append(since)
    if until:
        where.append("e.updated_at IS NOT NULL AND e.updated_at <= ?")
        params.append(until)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    rows = conn.execute(f"SELECT e.* FROM graph_edges e {where_sql} ORDER BY e.edge_id", params).fetchall()

    matched_rows: list[tuple[Any, dict[str, Any]]] = []
    for row in rows:
        edge_data = json.loads(row["edge_json"])
        if actor_id and (edge_data.get("actor") or {}).get("actor_id") != actor_id:
            continue
        matched_rows.append((row, edge_data))

    evidence_by_edge: dict[str, list[dict[str, Any]]] = {}
    if matched_rows:
        placeholders = ",".join("?" for _ in matched_rows)
        for ev_edge_id, ev_json in conn.execute(
            f"SELECT edge_id, evidence_json FROM graph_evidence WHERE edge_id IN ({placeholders}) ORDER BY evidence_id",
            [row["edge_id"] for row, _ in matched_rows],
        ):
            evidence_by_edge.setdefault(str(ev_edge_id), []).append(json.loads(ev_json))

    result: list[dict[str, Any]] = []
    for row, edge_data in matched_rows:
        evidence = evidence_by_edge.get(str(row["edge_id"]), [])
        if origins:
            evidence = [item for item in evidence if item.get("origin") in origins]
            if not evidence:
                continue
        result.append({**edge_data, "evidence": evidence})
    return {"edges": result, "truncated": False, "degraded_sources": []}


def query_paths(
    conn: sqlite3.Connection,
    *,
    start_node_id: str,
    predicates: list[str] | None = None,
    origins: list[str] | None = None,
    direction: str = "out",
    max_depth: int = 3,
    budget: int = 500,
) -> dict[str, Any]:
    """Run a bounded breadth-first traversal and return evidence-bearing paths."""
    depth_limit = max(1, min(int(max_depth), 6))
    budget_limit = max(1, min(int(budget), 5000))
    origin_filter = set(origins or [])
    where = ["effective_state = 'active'"]
    params: list[Any] = []
    if predicates:
        where.append("predicate IN (" + ",".join("?" for _ in predicates) + ")")
        params.extend(predicates)
    rows = conn.execute(
        f"SELECT edge_id, edge_json FROM graph_edges WHERE {' AND '.join(where)} ORDER BY edge_id",
        params,
    ).fetchall()
    evidence_by_edge: dict[str, list[dict[str, Any]]] = {}
    if rows:
        for ev_edge_id, ev_json in conn.execute(
            "SELECT edge_id, evidence_json FROM graph_evidence ORDER BY edge_id, evidence_id"
        ):
            evidence_by_edge.setdefault(str(ev_edge_id), []).append(json.loads(ev_json))
    adjacency: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for row in rows:
        evidence = evidence_by_edge.get(str(row["edge_id"]), [])
        if origin_filter and not any(item["origin"] in origin_filter for item in evidence):
            continue
        edge = {**json.loads(row["edge_json"]), "evidence": evidence}
        if direction in ("out", "both"):
            adjacency.setdefault(edge["source_node_id"], []).append((edge["target_node_id"], edge))
        if direction in ("in", "both"):
            adjacency.setdefault(edge["target_node_id"], []).append((edge["source_node_id"], {**edge, "traversed_reverse": True}))

    queue: deque[tuple[str, list[str], list[dict[str, Any]]]] = deque([(start_node_id, [start_node_id], [])])
    paths: list[dict[str, Any]] = []
    visited_states = 0
    while queue and visited_states < budget_limit:
        current, node_path, edge_path = queue.popleft()
        if edge_path:
            paths.append({"node_ids": node_path, "edges": edge_path})
        if len(edge_path) >= depth_limit:
            continue
        for next_node, edge in adjacency.get(current, []):
            visited_states += 1
            if visited_states >= budget_limit:
                break
            if next_node in node_path:
                continue
            queue.append((next_node, [*node_path, next_node], [*edge_path, edge]))
    return {"paths": paths, "truncated": bool(queue), "degraded_sources": []}
