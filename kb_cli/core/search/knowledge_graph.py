"""Unified SQLite knowledge graph projection and query engine."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from kb_cli.core.db import chunked
from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.extraction.state import strip_extraction_section
from kb_cli.core.search.markdown_links import markdown_link_locations, resolve_markdown_relations


def _stable_id(prefix: str, *parts: str) -> str:
    raw = "\0".join(parts).encode("utf-8")
    return f"{prefix}_{hashlib.sha256(raw).hexdigest()[:32]}"


def stable_edge_id(source_doc_id: str, predicate: str, target_doc_id: str) -> str:
    return stable_node_edge_id(f"doc:{source_doc_id}", predicate, f"doc:{target_doc_id}")


def stable_node_edge_id(source_node_id: str, predicate: str, target_node_id: str) -> str:
    return _stable_id("edge", source_node_id, predicate, target_node_id)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_REVIEWS_WARNING_KEY = "edge_reviews_warning"


def _canonical_reviews_path(root: Path) -> Path:
    return root / "kb" / "edge-reviews.json"


def _legacy_reviews_path(root: Path) -> Path:
    return root / ".kb-cli" / "edge-reviews.json"


def _selected_reviews_path(root: Path) -> Path:
    canonical = _canonical_reviews_path(root)
    return canonical if canonical.exists() else _legacy_reviews_path(root)


def graph_projection_is_pending(conn: sqlite3.Connection) -> bool:
    """Return whether the unified graph projection still needs an index run."""
    state = conn.execute(
        "SELECT value FROM index_meta WHERE key = 'graph_projection_state'"
    ).fetchone()
    if state:
        return str(state[0]) == "pending"

    # A marker-less index may have been migrated by an older release. Only the
    # empty-graph + stored-relations shape is ambiguous and needs re-projection.
    tables_exist = all(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
        for table in ("graph_nodes", "graph_edges", "graph_evidence")
    )
    if not tables_exist:
        return True
    return bool(
        conn.execute("SELECT 1 FROM doc_relations LIMIT 1").fetchone()
        and not conn.execute("SELECT 1 FROM graph_edges LIMIT 1").fetchone()
    )


def require_graph_projection_ready(conn: sqlite3.Connection) -> None:
    """Stop graph reads while an index upgrade awaits explicit projection."""
    if graph_projection_is_pending(conn):
        raise KBError(
            code="GRAPH_PROJECTION_PENDING",
            message="The graph projection is pending. Run 'kb-cli index' to build it.",
            exit_code=EXIT_ERROR,
        )


def read_edge_reviews(root: Path) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Return stored review decisions, or no decisions plus a warning when the file is unusable.

    A missing file only means that nothing has been reviewed yet. A file that exists
    but cannot be read as a JSON object of decision objects is reported through the
    warning, so each caller decides whether that state is fatal.
    """
    path = _selected_reviews_path(root)
    if not path.exists():
        return {}, None
    shown_path = path.relative_to(root).as_posix()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, f"{shown_path} could not be read ({exc}); stored review decisions were ignored"
    if not isinstance(data, dict) or not all(isinstance(entry, dict) for entry in data.values()):
        return {}, f"{shown_path} is not a JSON object of review decisions; stored review decisions were ignored"
    return data, None


def _preserve_corrupt_edge_reviews(path: Path) -> Path | None:
    """Copy a damaged review file aside so manual repair keeps access to its bytes."""
    backup = path.parents[1] / ".kb-cli" / "edge-reviews.corrupt.json"
    try:
        backup.parent.mkdir(parents=True, exist_ok=True)
        data = path.read_bytes()
        # Repeated refusals of the same damaged file must not rewrite the copy.
        if not backup.is_file() or backup.read_bytes() != data:
            backup.write_bytes(data)
    except OSError:
        return None
    return backup


def load_edge_reviews(root: Path) -> dict[str, dict[str, Any]]:
    """Load decisions for a read-modify-write cycle, refusing to build on a damaged file."""
    reviews, warning = read_edge_reviews(root)
    if warning is None:
        return reviews
    path = _selected_reviews_path(root)
    backup = _preserve_corrupt_edge_reviews(path)
    raise KBError(
        code="EDGE_REVIEWS_CORRUPT",
        message=f"{warning}. Nothing was written: fix or remove the file before reviewing relationships again.",
        exit_code=EXIT_ERROR,
        details={"path": str(path), "backup_path": str(backup) if backup else None},
    )


def edge_reviews_warning(conn: sqlite3.Connection) -> str | None:
    """Return the warning recorded when the last projection ignored unreadable decisions."""
    row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (_REVIEWS_WARNING_KEY,)).fetchone()
    if not row or row[0] is None:
        return None
    try:
        warning = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return str(warning) if warning else None


def _write_edge_reviews(root: Path, reviews: dict[str, dict[str, Any]]) -> None:
    path = _canonical_reviews_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(reviews, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def migrate_legacy_edge_reviews(root: Path, *, fail_on_corrupt: bool = False) -> None:
    """Move valid legacy decisions to the canonical knowledge-base path atomically."""
    canonical = _canonical_reviews_path(root)
    legacy = _legacy_reviews_path(root)
    if canonical.exists() or not legacy.exists():
        return
    reviews, warning = read_edge_reviews(root)
    if warning:
        if fail_on_corrupt:
            load_edge_reviews(root)
        return
    _write_edge_reviews(root, reviews)
    legacy.unlink()


def save_edge_review(
    root: Path,
    edge_id: str,
    *,
    review_state: str,
    actor: dict[str, str],
    reason: str | None = None,
) -> dict[str, Any]:
    """Persist an explicit review or rejection decision for a graph edge."""
    migrate_legacy_edge_reviews(root, fail_on_corrupt=True)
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
    migrate_legacy_edge_reviews(root, fail_on_corrupt=True)
    reviews = load_edge_reviews(root)
    if edge_id in reviews:
        reviews.pop(edge_id, None)
        _write_edge_reviews(root, reviews)


def project_graph_in_tx(conn: sqlite3.Connection, root: Path) -> str | None:
    """Rebuild the unified graph projection inside the active index transaction.

    Returns a warning when stored review decisions were unreadable and therefore
    ignored; the projection then behaves as if nothing had been reviewed.
    """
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
                "origin": str(origin),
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
    target_lookup = resolve_markdown_relations(conn)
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

    # Indexing must survive a damaged decision file; the warning is what makes that visible.
    reviews, review_warning = read_edge_reviews(root)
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
        elif any(item.get("origin") == "metadata" and item.get("review_state") == "confirmed" for item in evidence_list):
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
        editorial_note = next((item.get("note") for item in evidence_list if item.get("origin") == "metadata" and item.get("note")), None)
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
    conn.execute(
        "INSERT OR REPLACE INTO index_meta(key,value) VALUES(?,?)",
        (_REVIEWS_WARNING_KEY, _json(review_warning)),
    )
    conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES('graph_projection_state','ready')")
    return review_warning


def get_unresolved_references(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    row = conn.execute("SELECT value FROM index_meta WHERE key='graph_unresolved_json'").fetchone()
    if not row:
        return []
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


GRAPH_DIRECTIONS = ("out", "in", "both")
EFFECTIVE_STATES = ("active", "rejected", "needs_review", "any")
REVIEW_STATES = ("draft", "confirmed", "rejected")
EVIDENCE_ORIGINS = ("metadata", "markdown", "codegraph", "extraction", "metadata_entity")
# Query aliases for stored origins. `editorial` was the name the graph query used
# for relationships stored in document metadata before the vocabulary was unified.
ORIGIN_ALIASES = {"editorial": "metadata"}


def canonical_origin(origin: str) -> str:
    """Return the current public spelling for a stored or queried origin."""
    return ORIGIN_ALIASES.get(origin, origin)


def origin_filter_values(origins: list[str] | None) -> list[str] | None:
    """Include legacy stored spellings when matching a canonical filter."""
    if not origins:
        return origins
    values: list[str] = []
    for origin in origins:
        canonical = canonical_origin(origin)
        if canonical not in values:
            values.append(canonical)
        if canonical == "metadata" and "editorial" not in values:
            values.append("editorial")
    return values


def canonicalize_origins(origins: Iterable[Any]) -> list[str]:
    """Normalize an origin list read from a stored graph projection."""
    return list(dict.fromkeys(canonical_origin(str(origin)) for origin in origins))


def normalize_origins(origins: list[str] | None) -> list[str] | None:
    """Map origin filter aliases to the stored values that every interface reports."""
    if not origins:
        return origins
    return list(dict.fromkeys(canonical_origin(origin) for origin in origins))


def _invalid_filter(code: str, option: str, value: str, valid: tuple[str, ...]) -> KBError:
    return KBError(
        code=code,
        message=f"Invalid {option} '{value}'. Expected one of: {', '.join(valid)}.",
        exit_code=EXIT_ERROR,
        details={"valid_values": list(valid)},
    )


def normalize_graph_time(option: str, value: str | None) -> str | None:
    """Render an ISO 8601 bound the way ``utc_now_iso`` does.

    ``updated_at`` is compared as text, so a bound in another spelling (space
    separator, offset, ``Z``) would order wrongly instead of failing. A value
    without an offset is read as UTC.
    """
    if value is None:
        return None
    try:
        # Python 3.11 added support for the UTC `Z` suffix in fromisoformat;
        # accept the same ISO spelling on the project's Python 3.10 minimum.
        parse_value = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(parse_value)
    except ValueError:
        raise KBError(
            code="INVALID_TIMESTAMP",
            message=f"Invalid {option} '{value}'. Expected an ISO 8601 timestamp such as 2026-01-31 or 2026-01-31T00:00:00Z.",
            exit_code=EXIT_ERROR,
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_graph_query(
    *,
    direction: str,
    effective_state: str | None = None,
    review_state: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> tuple[str | None, str | None]:
    """Reject filter values that would otherwise match nothing and look like an empty graph.

    Every entry point shares this check, so an unknown enum or an unparseable
    time is reported instead of being answered with zero results. Returns the
    normalized ``(since, until)`` bounds; ``None`` means the filter is absent.
    """
    if direction not in GRAPH_DIRECTIONS:
        # Same concept and code as `search --relation-direction`.
        raise _invalid_filter("INVALID_RELATION_DIRECTION", "--direction", direction, GRAPH_DIRECTIONS)
    if effective_state is not None and effective_state not in EFFECTIVE_STATES:
        raise _invalid_filter("INVALID_EFFECTIVE_STATE", "--effective-state", effective_state, EFFECTIVE_STATES)
    if review_state is not None and review_state not in REVIEW_STATES:
        raise _invalid_filter("INVALID_REVIEW_STATE", "--review-state", review_state, REVIEW_STATES)
    return normalize_graph_time("--since", since), normalize_graph_time("--until", until)


EDGE_QUERY_LIMIT = 5000


def _list_filters(predicates: list[str] | None, origins: list[str] | None) -> tuple[list[str], list[Any]]:
    """SQL for the relationship-type and evidence-origin filters, shared by edge and path queries."""
    clauses: list[str] = []
    params: list[Any] = []
    origins = origin_filter_values(normalize_origins(origins))
    if predicates:
        clauses.append("e.predicate IN (" + ",".join("?" for _ in predicates) + ")")
        params.extend(predicates)
    if origins:
        # Applied in SQL so that a LIMIT never cuts before this filter is considered.
        clauses.append(
            "EXISTS (SELECT 1 FROM graph_evidence v WHERE v.edge_id = e.edge_id AND v.origin IN ("
            + ",".join("?" for _ in origins)
            + "))"
        )
        params.extend(origins)
    return clauses, params


def _evidence_by_edge(conn: sqlite3.Connection, edge_ids: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """Load the evidence of the given edges in batched IN lists, ordered by evidence ID."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for batch in chunked(sorted(set(edge_ids))):
        placeholders = ",".join("?" for _ in batch)
        for edge_id, evidence_json in conn.execute(
            f"SELECT edge_id, evidence_json FROM graph_evidence WHERE edge_id IN ({placeholders}) "
            "ORDER BY edge_id, evidence_id",
            list(batch),
        ):
            item = json.loads(evidence_json)
            if item.get("origin"):
                item["origin"] = canonical_origin(str(item["origin"]))
            grouped.setdefault(str(edge_id), []).append(item)
    return grouped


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
    limit: int = EDGE_QUERY_LIMIT,
) -> dict[str, Any]:
    """Query projected graph edges and their supporting evidence.

    At most ``limit`` edges are returned; ``truncated`` says whether more matched.
    """
    require_graph_projection_ready(conn)
    limit = max(1, int(limit))
    since, until = validate_graph_query(
        direction=direction, effective_state=effective_state, review_state=review_state, since=since, until=until
    )
    origins = normalize_origins(origins)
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
    list_clauses, list_params = _list_filters(predicates, origins)
    where.extend(list_clauses)
    params.extend(list_params)
    if since:
        where.append("e.updated_at IS NOT NULL AND e.updated_at >= ?")
        params.append(since)
    if until:
        where.append("e.updated_at IS NOT NULL AND e.updated_at <= ?")
        params.append(until)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    # The actor sits inside the edge payload, so that filter has to read every match
    # before the cut. Without it the limit applies in SQL.
    rows = conn.execute(
        f"SELECT e.* FROM graph_edges e {where_sql} ORDER BY e.edge_id{'' if actor_id else ' LIMIT ?'}",
        [*params, *([] if actor_id else [limit + 1])],
    ).fetchall()

    matched_rows: list[tuple[Any, dict[str, Any]]] = []
    for row in rows:
        edge_data = json.loads(row["edge_json"])
        edge_data["origins"] = canonicalize_origins(edge_data.get("origins") or [])
        if actor_id and (edge_data.get("actor") or {}).get("actor_id") != actor_id:
            continue
        matched_rows.append((row, edge_data))

    truncated = len(matched_rows) > limit
    matched_rows = matched_rows[:limit]
    evidence_by_edge = _evidence_by_edge(conn, [str(row["edge_id"]) for row, _ in matched_rows])
    result: list[dict[str, Any]] = []
    for row, edge_data in matched_rows:
        evidence = evidence_by_edge.get(str(row["edge_id"]), [])
        if origins:
            evidence = [item for item in evidence if item.get("origin") in origins]
        result.append({**edge_data, "evidence": evidence})
    return {"edges": result, "truncated": truncated, "degraded_sources": []}


def _path_adjacency(
    conn: sqlite3.Connection,
    *,
    start_node_id: str,
    predicates: list[str] | None,
    origins: list[str] | None,
    direction: str,
    depth_limit: int,
) -> dict[str, list[tuple[str, Any, bool]]]:
    """Load the edges a traversal from ``start_node_id`` can reach within ``depth_limit``.

    Nodes are expanded level by level through the indexed endpoint columns, so the
    cost follows the queried neighbourhood instead of the size of the graph. Each
    adjacency entry is ``(next_node, edge_row, traversed_reverse)``.
    """
    where = ["e.effective_state = 'active'"]
    params: list[Any] = []
    list_clauses, list_params = _list_filters(predicates, origins)
    where.extend(list_clauses)
    params.extend(list_params)
    side_columns = [
        column
        for column, usable in (
            ("e.source_node_id", direction in ("out", "both")),
            ("e.target_node_id", direction in ("in", "both")),
        )
        if usable
    ]

    reached = {start_node_id}
    expanded: set[str] = set()
    seen_edges: set[str] = set()
    adjacency: dict[str, list[tuple[str, Any, bool]]] = {}
    for _ in range(depth_limit):
        frontier = sorted(reached - expanded)
        if not frontier:
            break
        expanded.update(frontier)
        level_rows: list[Any] = []
        for batch in chunked(frontier):
            sides = " OR ".join(
                f"{column} IN ({','.join('?' for _ in batch)})" for column in side_columns
            )
            level_rows.extend(
                conn.execute(
                    f"SELECT e.* FROM graph_edges e WHERE {' AND '.join(where)} AND ({sides}) ORDER BY e.edge_id",
                    [*params, *(list(batch) * len(side_columns))],
                ).fetchall()
            )
        new_nodes: set[str] = set()
        for row in sorted(level_rows, key=lambda item: str(item["edge_id"])):
            if str(row["edge_id"]) in seen_edges:
                continue
            seen_edges.add(str(row["edge_id"]))
            source, target = str(row["source_node_id"]), str(row["target_node_id"])
            if direction in ("out", "both"):
                adjacency.setdefault(source, []).append((target, row, False))
            if direction in ("in", "both"):
                adjacency.setdefault(target, []).append((source, row, True))
            new_nodes.update((source, target))
        if new_nodes <= reached:
            break
        reached |= new_nodes
    # Entries for one node arrive from different levels; traversal order stays by edge ID.
    for entries in adjacency.values():
        entries.sort(key=lambda entry: str(entry[1]["edge_id"]))
    return adjacency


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
    """Run a bounded breadth-first traversal and return evidence-bearing paths.

    ``budget`` is the number of paths returned, shortest first. ``truncated`` is set
    when that number is reached: whether more paths exist is then unknown, so the
    caller is told the list may be short. The depth bound is not a truncation.
    """
    require_graph_projection_ready(conn)
    validate_graph_query(direction=direction)
    depth_limit = max(1, min(int(max_depth), 6))
    budget_limit = max(1, min(int(budget), 5000))
    adjacency = _path_adjacency(
        conn,
        start_node_id=start_node_id,
        predicates=predicates,
        origins=origins,
        direction=direction,
        depth_limit=depth_limit,
    )

    queue: deque[tuple[str, list[str], list[tuple[Any, bool]]]] = deque([(start_node_id, [start_node_id], [])])
    found: list[tuple[list[str], list[tuple[Any, bool]]]] = []
    truncated = False
    while queue:
        current, node_path, edge_refs = queue.popleft()
        if edge_refs:
            found.append((node_path, edge_refs))
            if len(found) >= budget_limit:
                truncated = True
                break
        # Nothing this node could enqueue would be returned once the queued paths
        # alone reach the budget, so expanding it is skipped.
        if len(edge_refs) >= depth_limit or len(found) + len(queue) >= budget_limit:
            continue
        for next_node, row, reverse in adjacency.get(current, []):
            if next_node in node_path:
                continue
            queue.append((next_node, [*node_path, next_node], [*edge_refs, (row, reverse)]))

    evidence_by_edge = _evidence_by_edge(conn, [str(row["edge_id"]) for _, refs in found for row, _ in refs])
    materialized: dict[tuple[str, bool], dict[str, Any]] = {}

    def as_edge(row: Any, reverse: bool) -> dict[str, Any]:
        key = (str(row["edge_id"]), reverse)
        if key not in materialized:
            edge = {**json.loads(row["edge_json"]), "evidence": evidence_by_edge.get(key[0], [])}
            edge["origins"] = canonicalize_origins(edge.get("origins") or [])
            if reverse:
                edge["traversed_reverse"] = True
            materialized[key] = edge
        return materialized[key]

    return {
        "paths": [
            {"node_ids": node_path, "edges": [as_edge(row, reverse) for row, reverse in refs]}
            for node_path, refs in found
        ],
        "truncated": truncated,
        "degraded_sources": [],
    }
