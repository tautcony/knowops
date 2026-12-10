"""Unified SQLite knowledge graph projection and query engine."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from sqlalchemy import delete, exists, func, inspect, literal, or_, select
from sqlalchemy.orm import Session

from kb_cli.core.db import chunked, upsert_rows
from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.search.degree import refresh_node_degrees
from kb_cli.core.io_utils import atomic_write_json
from kb_cli.core.lock import workspace_lock
from kb_cli.core.models.index import (
    CodeEdge,
    CodeSymbol,
    DocEntity,
    DocsMeta,
    DocTag,
    GraphEdge,
    GraphEvidence,
    GraphNode,
    IndexMeta,
)
from kb_cli.core.search.markdown_links import markdown_link_locations, resolve_markdown_relations

VALID_RELATION_TYPES: frozenset[str] = frozenset(
    {
        "implements",
        "depends_on",
        "references",
        "uses_config",
        "reads_table",
        "writes_table",
        "tests",
        "causes",
        "resolves",
        "supersedes",
    }
)
GRAPH_EDGE_PREDICATES: frozenset[str] = VALID_RELATION_TYPES | frozenset(
    {"declares", "calls", "imports", "extends", "mentions"}
)


def _stable_id(prefix: str, *parts: str) -> str:
    raw = "\0".join(parts).encode("utf-8")
    return f"{prefix}_{hashlib.sha256(raw).hexdigest()[:32]}"


def stable_edge_id(source_doc_id: str, predicate: str, target_doc_id: str) -> str:
    return stable_node_edge_id(f"doc:{source_doc_id}", predicate, f"doc:{target_doc_id}")


def stable_node_edge_id(source_node_id: str, predicate: str, target_node_id: str) -> str:
    return _stable_id("edge", source_node_id, predicate, target_node_id)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


_ORIGINS_JSON_CACHE: dict[tuple[str, ...], str] = {}


def _origins_json(origins: list[str]) -> str:
    key = tuple(origins)
    cached = _ORIGINS_JSON_CACHE.get(key)
    if cached is None:
        cached = json.dumps(origins, ensure_ascii=False, separators=(",", ":"))
        _ORIGINS_JSON_CACHE[key] = cached
    return cached


_REVIEWS_WARNING_KEY = "edge_reviews_warning"


def _canonical_reviews_path(root: Path) -> Path:
    from kb_cli.core.paths import edge_reviews_path

    return edge_reviews_path(root)


def _legacy_reviews_path(root: Path) -> Path:
    return root / ".kb-cli" / "edge-reviews.json"


def _selected_reviews_path(root: Path) -> Path:
    canonical = _canonical_reviews_path(root)
    return canonical if canonical.exists() else _legacy_reviews_path(root)


def graph_projection_is_pending(session: Session) -> bool:
    """Return whether the unified graph projection still needs an index run."""
    state = session.execute(
        select(IndexMeta.value).where(IndexMeta.key == "graph_projection_state")
    ).scalar_one_or_none()
    if state is not None:
        return str(state) == "pending"

    insp = inspect(session.connection())
    tables_exist = all(insp.has_table(table) for table in ("graph_nodes", "graph_edges", "graph_evidence"))
    if not tables_exist:
        return True
    if not insp.has_table("doc_relations"):
        return False
    has_legacy = session.execute(select(literal(1)).select_from(
        __import__("sqlalchemy").table("doc_relations")
    ).limit(1)).first()
    has_edges = session.execute(select(GraphEdge.edge_id).limit(1)).first()
    return bool(has_legacy and not has_edges)


def require_graph_projection_ready(session: Session) -> None:
    """Stop graph reads while an index upgrade awaits explicit projection."""
    if graph_projection_is_pending(session):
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


def _preserve_corrupt_edge_reviews(root: Path, path: Path) -> Path | None:
    """Copy a damaged review file aside so manual repair keeps access to its bytes."""
    from kb_cli.core.paths import runtime_dir

    backup = runtime_dir(root) / "edge-reviews.corrupt.json"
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
    backup = _preserve_corrupt_edge_reviews(root, path)
    raise KBError(
        code="EDGE_REVIEWS_CORRUPT",
        message=f"{warning}. Nothing was written: fix or remove the file before reviewing relationships again.",
        exit_code=EXIT_ERROR,
        details={"path": str(path), "backup_path": str(backup) if backup else None},
    )


def edge_reviews_warning(session: Session) -> str | None:
    """Return the warning recorded when the last projection ignored unreadable decisions."""
    val = session.execute(
        select(IndexMeta.value).where(IndexMeta.key == _REVIEWS_WARNING_KEY)
    ).scalar_one_or_none()
    if val is None:
        return None
    try:
        warning = json.loads(val)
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


def _extract_metadata_evidence(
    session: Session,
    root: Path,
    nodes: dict[str, dict[str, Any]],
    doc_cache: dict[str, tuple[Any, Any, Any, Any, str]],
    add_evidence: Any,
    unresolved: list[dict[str, Any]],
) -> None:
    """Extract human-declared relations directly from committed doc.meta.json files."""
    for row in session.execute(select(DocsMeta.doc_id, DocsMeta.path)).mappings().all():
        source = str(row["doc_id"])
        meta_path = root / str(row["path"]) / "doc.meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for rel in meta.get("relations") or []:
            if not isinstance(rel, dict):
                continue
            rel_type = str(rel.get("type") or "")
            target = str(rel.get("target_doc_id") or "")
            if not rel_type or not target:
                continue
            source_id, target_id = f"doc:{source}", f"doc:{target}"
            if source_id not in nodes or target_id not in nodes:
                unresolved.append(
                    {
                        "source_node_id": source_id,
                        "predicate": rel_type,
                        "target_node_id": target_id,
                        "origin": "metadata",
                        "locator": {"doc_id": source, "target_doc_id": target},
                        "resolution": "unresolved",
                    }
                )
                continue
            evidence_id = _stable_id("ev", "metadata", source, rel_type, target)
            doc_updated = (doc_cache.get(source) or (None, None, None, None, ""))[3]
            add_evidence(
                source_id,
                rel_type,
                target_id,
                evidence_id=evidence_id,
                detail={
                    "origin": "metadata",
                    "producer": "doc.meta.json",
                    "source_revision": nodes[source_id]["content_revision"],
                    "locator": {"kind": "metadata_relation", "doc_id": source, "target_doc_id": target},
                    "note": rel.get("note"),
                    "resolution": "resolved",
                    "review_state": "confirmed",
                    "recorded_at": doc_updated,
                },
            )


def _extract_markdown_evidence(
    session: Session,
    doc_cache: dict[str, tuple[Any, Any, Any, Any, str]],
    add_evidence: Any,
    unresolved: list[dict[str, Any]],
    *,
    precomputed_md_links: dict[str, list[dict[str, int | str]]] | None = None,
) -> None:
    """Extract resolved Markdown body link evidence."""
    target_lookup = resolve_markdown_relations(session)
    occurrence_counts: dict[tuple[str, str, int], int] = {}
    for source, (doc_rev, doc_hash, source_file, doc_updated, base_md) in doc_cache.items():
        if precomputed_md_links is not None and source in precomputed_md_links:
            locs = precomputed_md_links[source]
        else:
            locs = markdown_link_locations(base_md, str(source_file or ""))
        for item in locs:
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


def _extract_ast_evidence(
    session: Session,
    nodes: dict[str, dict[str, Any]],
    add_node: Any,
    add_evidence: Any,
    unresolved: list[dict[str, Any]],
) -> None:
    """Extract AST symbol declarations, call/import/extend edges, and file-level doc edges."""
    symbol_doc: dict[str, str] = {}
    for row in session.execute(
        select(
            CodeSymbol.symbol_id,
            CodeSymbol.doc_id,
            CodeSymbol.repo_id,
            CodeSymbol.commit_sha,
            CodeSymbol.file_path,
            CodeSymbol.lang,
            CodeSymbol.kind,
            CodeSymbol.name,
            CodeSymbol.qualified_name,
            CodeSymbol.signature,
            CodeSymbol.start_line,
            CodeSymbol.end_line,
        )
    ).mappings().all():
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
            symbol_doc[str(row["symbol_id"])] = str(row["doc_id"])
            add_evidence(
                f"doc:{row['doc_id']}",
                "declares",
                sid,
                evidence_id=_stable_id("ev", "declares", str(row["symbol_id"]), str(row["commit_sha"])),
                detail={
                    "origin": "ast",
                    "producer": "symbol-parser",
                    "source_revision": str(row["commit_sha"]),
                    "locator": {"file_path": row["file_path"], "start_line": row["start_line"], "end_line": row["end_line"]},
                    "resolution": "resolved",
                    "review_state": "draft",
                },
            )

    seen_doc_edges: set[tuple[str, str, str]] = set()
    for row in session.execute(
        select(
            CodeEdge.source_symbol_id,
            CodeEdge.edge_type,
            CodeEdge.target_symbol_id,
            CodeEdge.target_name,
            CodeEdge.resolution_status,
            CodeEdge.commit_sha,
            CodeEdge.file_path,
            CodeEdge.line_no,
            CodeEdge.col_no,
            CodeSymbol.repo_id,
        )
        .join(CodeSymbol, CodeSymbol.symbol_id == CodeEdge.source_symbol_id)
        .order_by(CodeEdge.source_symbol_id, CodeEdge.edge_type, CodeEdge.line_no, CodeEdge.col_no)
    ).mappings().all():
        source_node = f"sym:{row['source_symbol_id']}"
        edge_type = str(row["edge_type"])
        if row["target_symbol_id"]:
            target_node = f"sym:{row['target_symbol_id']}"
        elif edge_type in ("reads_table", "writes_table"):
            target_node = f"table:{row['repo_id']}:{row['target_name']}"
            add_node(target_node, "table", str(row["commit_sha"]), {"namespace": row["repo_id"], "name": row["target_name"]})
        else:
            unresolved.append(
                {
                    "source_node_id": source_node,
                    "predicate": edge_type,
                    "target": row["target_name"],
                    "resolution": row["resolution_status"],
                }
            )
            continue
        add_evidence(
            source_node,
            edge_type,
            target_node,
            evidence_id=_stable_id(
                "ev",
                "ast",
                str(row["source_symbol_id"]),
                edge_type,
                str(row["target_name"]),
                str(row["commit_sha"]),
                str(row["file_path"]),
                str(row["line_no"]),
                str(row["col_no"]),
            ),
            detail={
                "origin": "ast",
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
        if row["target_symbol_id"] and edge_type in ("imports", "extends", "calls"):
            src_doc = symbol_doc.get(str(row["source_symbol_id"]))
            dst_doc = symbol_doc.get(str(row["target_symbol_id"]))
            if src_doc and dst_doc and src_doc != dst_doc:
                doc_edge_key = (src_doc, edge_type, dst_doc)
                if doc_edge_key not in seen_doc_edges:
                    seen_doc_edges.add(doc_edge_key)
                    add_evidence(
                        f"doc:{src_doc}",
                        edge_type,
                        f"doc:{dst_doc}",
                        evidence_id=_stable_id("ev", "ast_doc", src_doc, edge_type, dst_doc),
                        detail={
                            "origin": "ast",
                            "producer": "symbol-edge-parser",
                            "source_revision": str(row["commit_sha"]),
                            "locator": {
                                "file_path": row["file_path"],
                                "line": row["line_no"],
                                "target_name": row["target_name"],
                            },
                            "resolution": "resolved",
                            "review_state": "draft",
                        },
                    )


def _extract_extraction_evidence(
    session: Session,
    root: Path,
    nodes: dict[str, dict[str, Any]],
    add_evidence: Any,
) -> None:
    """Extract adopted extraction reference citations."""
    for row in session.execute(select(DocsMeta.doc_id, DocsMeta.path)).mappings().all():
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


def _extract_entity_evidence(
    session: Session,
    add_node: Any,
    add_evidence: Any,
) -> None:
    """Extract typed metadata entity nodes and mentions evidence."""
    for row in session.execute(
        select(DocsMeta.doc_id, DocsMeta.source_id, DocEntity.entity, DocEntity.entity_kind).join(
            DocsMeta, DocsMeta.doc_id == DocEntity.doc_id
        )
    ).mappings().all():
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


_IDENT_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{6,}")
_FNAME_TOKEN_RE = re.compile(r"[a-z0-9_.-]+\.[a-z0-9_]{1,12}")


def _extract_inferred_evidence(
    session: Session,
    root: Path,
    nodes: dict[str, dict[str, Any]],
    doc_cache: dict[str, tuple[Any, Any, Any, Any, str]],
    add_evidence: Any,
    *,
    limit_per_doc: int = 15,
) -> None:
    """Project derived doc <-> code symbol-mention and shared-entity edges as origin='inferred'."""
    doc_rows = {
        str(r["doc_id"]): dict(r)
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
    if not doc_rows:
        return

    # 1. Preload shared entities in a single query instead of N self-join queries.
    entity_docs: dict[str, set[str]] = {}
    doc_entities: dict[str, list[tuple[str, str]]] = {}
    for ent_did, ent_val, ent_lower in session.execute(
        select(DocEntity.doc_id, DocEntity.entity, DocEntity.entity_lower).where(func.length(DocEntity.entity) >= 4)
    ).all():
        if ent_did not in doc_rows or not ent_val:
            continue
        el = str(ent_lower or "")
        ev = str(ent_val)
        entity_docs.setdefault(el, set()).add(ent_did)
        doc_entities.setdefault(ent_did, []).append((el, ev))

    # 2. Pre-index code symbols & file paths once for O(1) inverted doc<->code matching.
    sym_rows = session.execute(
        select(
            CodeSymbol.doc_id,
            CodeSymbol.file_path,
            CodeSymbol.name,
            CodeSymbol.kind,
        )
    ).all()

    by_fname: dict[str, list[tuple[str, str, str, str]]] = {}
    ident_to_cids: dict[str, set[str]] = {}
    non_ident_syms: list[tuple[str, str, re.Pattern[str]]] = []
    seen_fpaths: set[tuple[str, str]] = set()
    seen_non_ident: set[tuple[str, str]] = set()
    for sym_did, fpath_raw, sname_raw, kind in sym_rows:
        if sym_did not in doc_rows:
            continue
        if fpath_raw:
            fpath = str(fpath_raw)
            if (sym_did, fpath) not in seen_fpaths:
                seen_fpaths.add((sym_did, fpath))
                fname = Path(fpath).name
                if fname:
                    by_fname.setdefault(fname.lower(), []).append((sym_did, fpath, fpath.lower(), fname))
        if kind in ("class", "interface", "function", "table") and sname_raw:
            sname = str(sname_raw)
            if len(sname) >= 6:
                if _IDENT_TOKEN_RE.fullmatch(sname):
                    ident_to_cids.setdefault(sname, set()).add(sym_did)
                elif (sym_did, sname) not in seen_non_ident:
                    seen_non_ident.add((sym_did, sname))
                    non_ident_syms.append((sym_did, sname, re.compile(rf"\b{re.escape(sname)}\b")))

    all_candidates: dict[str, dict[str, tuple[str, float, str]]] = {}

    def _record_for(src_id: str, tgt_id: str, rel_type: str, score: float, reason: str) -> None:
        if src_id == tgt_id:
            return
        cmap = all_candidates.setdefault(src_id, {})
        cur = cmap.get(tgt_id)
        if cur is None or score > cur[1]:
            cmap[tgt_id] = (rel_type, score, reason)

    # 3. Scan only non-code docs once to produce both doc->code ('references') and code->doc ('implements').
    if sym_rows:
        for md_did, info in doc_rows.items():
            if info.get("category") == "code":
                continue
            ddir = root / str(info["path"])
            md_fp = ddir / "doc.md"
            ext_fp = ddir / "extraction.md"
            md_text = md_fp.read_text(encoding="utf-8", errors="replace") if md_fp.is_file() else ""
            ext_text = ext_fp.read_text(encoding="utf-8", errors="replace") if ext_fp.is_file() else ""
            doc_text = f"{md_text}\n{ext_text}" if ext_text else md_text
            if not doc_text.strip():
                continue

            doc_text_lower = doc_text.lower()
            md_lower = md_text.lower() if ext_text else doc_text_lower
            doc_tokens = set(_IDENT_TOKEN_RE.findall(doc_text))
            md_tokens = set(_IDENT_TOKEN_RE.findall(md_text)) if ext_text else doc_tokens
            doc_fnames = set(_FNAME_TOKEN_RE.findall(doc_text_lower))

            for fname_l in doc_fnames & by_fname.keys():
                entries = by_fname[fname_l]
                in_md = fname_l in md_lower
                for code_did, fpath, fpath_l, fname in entries:
                    if len(fpath) >= 5 and fpath_l in doc_text_lower:
                        _record_for(md_did, code_did, "references", 10.0, f"文档提及代码路径 `{fpath}`")
                        if in_md and fpath_l in md_lower:
                            _record_for(code_did, md_did, "implements", 10.0, f"该文档提及本代码路径 `{fpath}`")
                    elif len(fname) >= 6:
                        _record_for(md_did, code_did, "references", 7.0, f"文档提及代码文件 `{fname}`")
                        if in_md:
                            _record_for(code_did, md_did, "implements", 7.0, f"该文档提及本代码文件 `{fname}`")

            for sname in doc_tokens & ident_to_cids.keys():
                in_md = sname in md_tokens
                for code_did in ident_to_cids[sname]:
                    _record_for(md_did, code_did, "references", 6.0, f"文档提及代码符号 `{sname}`")
                    if in_md:
                        _record_for(code_did, md_did, "implements", 6.0, f"该文档提及本代码符号 `{sname}`")

            for code_did, sname, pat in non_ident_syms:
                if pat.search(doc_text):
                    _record_for(md_did, code_did, "references", 6.0, f"文档提及代码符号 `{sname}`")
                    if md_text and pat.search(md_text):
                        _record_for(code_did, md_did, "implements", 6.0, f"该文档提及本代码符号 `{sname}`")

    # 4. Shared-entity edges using preloaded DocEntity maps (skip ubiquitous boilerplate entities).
    max_entity_df = max(20, int(len(doc_rows) * 0.05))
    for did, info in doc_rows.items():
        ents = doc_entities.get(did)
        if not ents:
            continue
        cur_cat = info.get("category")
        grouped: dict[str, list[str]] = {}
        for el, ev in ents:
            peers = entity_docs.get(el, ())
            if len(peers) > max_entity_df:
                continue
            for other_id in peers:
                if other_id == did:
                    continue
                if cur_cat == "code" and doc_rows[other_id].get("category") == "code":
                    continue
                lst = grouped.setdefault(other_id, [])
                if ev not in lst and len(lst) < 3:
                    lst.append(ev)
        for other_id, shared_list in grouped.items():
            if shared_list:
                _record_for(
                    did,
                    other_id,
                    "references",
                    4.0 + min(3.0, float(len(shared_list))),
                    f"共享实体: {', '.join(shared_list)}",
                )

    for did, candidates in all_candidates.items():
        if not candidates:
            continue
        doc_updated = (doc_cache.get(did) or (None, None, None, None, ""))[3]
        ranked = sorted(candidates.items(), key=lambda item: (-item[1][1], item[0]))[:limit_per_doc]
        for tid, (rel_type, _score, reason) in ranked:
            source_node = f"doc:{did}"
            target_node = f"doc:{tid}"
            if source_node not in nodes or target_node not in nodes:
                continue
            add_evidence(
                source_node,
                rel_type,
                target_node,
                evidence_id=_stable_id("ev", "inferred", did, rel_type, tid),
                detail={
                    "origin": "inferred",
                    "producer": "graph-inference",
                    "source_revision": nodes[source_node]["content_revision"],
                    "locator": {"kind": "inferred_relation", "doc_id": did, "target_doc_id": tid},
                    "note": reason,
                    "resolution": "resolved",
                    "review_state": "draft",
                    "recorded_at": doc_updated,
                },
            )


def project_graph_in_tx(
    session: Session,
    root: Path,
    *,
    precomputed_md_links: dict[str, list[dict[str, int | str]]] | None = None,
    precomputed_bodies: dict[str, str] | None = None,
) -> str | None:
    """Rebuild the unified graph projection inside the active index transaction.

    Returns a warning when stored review decisions were unreadable and therefore
    ignored; the projection then behaves as if nothing had been reviewed.
    """
    nodes: dict[str, dict[str, Any]] = {}
    doc_cache: dict[str, tuple[Any, Any, Any, Any, str]] = {}

    for row in session.execute(
        select(
            DocsMeta.doc_id,
            DocsMeta.title,
            DocsMeta.path,
            DocsMeta.revision,
            DocsMeta.content_hash,
            DocsMeta.status,
            DocsMeta.source_file_path,
            DocsMeta.updated_at,
        )
    ).mappings().all():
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
            if precomputed_bodies is not None and doc_id in precomputed_bodies:
                doc_cache[doc_id] = (
                    row["revision"],
                    row["content_hash"],
                    row["source_file_path"],
                    row["updated_at"],
                    precomputed_bodies[doc_id],
                )
            else:
                body_path = root / str(row["path"]) / "doc.md"
                if body_path.is_file():
                    base_body = body_path.read_text(encoding="utf-8")
                    doc_cache[doc_id] = (
                        row["revision"],
                        row["content_hash"],
                        row["source_file_path"],
                        row["updated_at"],
                        base_body,
                    )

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

    _extract_metadata_evidence(session, root, nodes, doc_cache, add_evidence, unresolved)
    _extract_markdown_evidence(
        session,
        doc_cache,
        add_evidence,
        unresolved,
        precomputed_md_links=precomputed_md_links,
    )
    _extract_ast_evidence(session, nodes, add_node, add_evidence, unresolved)
    _extract_extraction_evidence(session, root, nodes, add_evidence)
    _extract_entity_evidence(session, add_node, add_evidence)
    _extract_inferred_evidence(session, root, nodes, doc_cache, add_evidence)

    # Indexing must survive a damaged decision file; the warning is what makes that visible.
    reviews, review_warning = read_edge_reviews(root)
    session.execute(delete(GraphNode))
    session.execute(delete(GraphEdge))
    session.execute(delete(GraphEvidence))

    node_rows = [
        {
            "node_id": node_id,
            "node_type": node["node_type"],
            "content_revision": node["content_revision"],
            "content_json": _json(node["content"]),
        }
        for node_id, node in nodes.items()
    ]
    upsert_rows(session, GraphNode, node_rows, conflict_cols=["node_id"])

    edge_rows: list[dict[str, Any]] = []
    evidence_rows: list[dict[str, Any]] = []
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
        editorial_note = next(
            (item.get("note") for item in evidence_list if item.get("origin") == "metadata" and item.get("note")),
            None,
        ) or next((item.get("note") for item in evidence_list if item.get("note")), None)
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
        edge_rows.append(
            {
                "edge_id": edge_id,
                "source_node_id": edge["source_node_id"],
                "predicate": edge["predicate"],
                "target_node_id": edge["target_node_id"],
                "resolution_state": resolution_state,
                "review_state": review_state,
                "effective_state": effective_state,
                "origins_json": _origins_json(origins),
                "updated_at": updated_at,
                "edge_json": _json(edge_meta),
            }
        )
        for evidence_id, evidence in evidence_map.items():
            evidence_rows.append(
                {
                    "evidence_id": evidence_id,
                    "edge_id": edge_id,
                    "origin": evidence["origin"],
                    "producer": evidence["producer"],
                    "source_revision": evidence["source_revision"],
                    "locator_json": _json(evidence["locator"]),
                    "evidence_json": _json(evidence),
                }
            )

    upsert_rows(session, GraphEdge, edge_rows, conflict_cols=["edge_id"])
    upsert_rows(session, GraphEvidence, evidence_rows, conflict_cols=["evidence_id"])
    upsert_rows(
        session,
        IndexMeta,
        [
            {"key": "graph_unresolved_json", "value": _json(unresolved)},
            {"key": _REVIEWS_WARNING_KEY, "value": _json(review_warning)},
            {"key": "graph_projection_state", "value": "ready"},
        ],
        conflict_cols=["key"],
    )
    refresh_node_degrees(session)
    upsert_rows(
        session,
        IndexMeta,
        [{"key": GRAPH_FACETS_KEY, "value": _json(compute_graph_facets(session))}],
        conflict_cols=["key"],
    )
    return review_warning


def get_unresolved_references(session: Session) -> list[dict[str, Any]]:
    val = session.execute(
        select(IndexMeta.value).where(IndexMeta.key == "graph_unresolved_json")
    ).scalar_one_or_none()
    if val is None:
        return []
    try:
        data = json.loads(val)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


GRAPH_FACETS_KEY = "graph_facets_json"
GRAPH_DIRECTIONS = ("out", "in", "both")
EFFECTIVE_STATES = ("active", "rejected", "needs_review", "any")
REVIEW_STATES = ("draft", "confirmed", "rejected")
EVIDENCE_ORIGINS = ("metadata", "markdown", "ast", "extraction", "inferred", "metadata_entity")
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
    return normalize_graph_time("--since", since), normalize_graph_time("--until", until)


EDGE_QUERY_LIMIT = 5000


def _list_filters(predicates: list[str] | None, origins: list[str] | None) -> list[Any]:
    """SQLAlchemy filter expressions for relationship-type and evidence-origin filters."""
    clauses: list[Any] = []
    origins = origin_filter_values(normalize_origins(origins))
    if predicates:
        clauses.append(GraphEdge.predicate.in_(predicates))
    if origins:
        clauses.append(
            exists(
                select(1).where(
                    GraphEvidence.edge_id == GraphEdge.edge_id,
                    GraphEvidence.origin.in_(origins),
                )
            )
        )
    return clauses


def _evidence_by_edge(session: Session, edge_ids: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """Load the evidence of the given edges in batched IN lists, ordered by evidence ID."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for batch in chunked(sorted(set(edge_ids))):
        rows = session.execute(
            select(GraphEvidence.edge_id, GraphEvidence.evidence_json)
            .where(GraphEvidence.edge_id.in_(batch))
            .order_by(GraphEvidence.edge_id, GraphEvidence.evidence_id)
        ).all()
        for edge_id, evidence_json in rows:
            item = json.loads(evidence_json)
            if item.get("origin"):
                item["origin"] = canonical_origin(str(item["origin"]))
            grouped.setdefault(str(edge_id), []).append(item)
    return grouped


def query_edges(
    session: Session,
    *,
    node_id: str | None = None,
    direction: str = "both",
    predicates: list[str] | None = None,
    origins: list[str] | None = None,
    actor_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    effective_state: str = "active",
    include_deprecated: bool = False,
    limit: int = EDGE_QUERY_LIMIT,
) -> dict[str, Any]:
    """Query projected graph edges and their supporting evidence.

    At most ``limit`` edges are returned; ``truncated`` says whether more matched.
    """
    require_graph_projection_ready(session)
    limit = max(1, int(limit))
    since, until = validate_graph_query(
        direction=direction, effective_state=effective_state, since=since, until=until
    )
    origins = normalize_origins(origins)
    where: list[Any] = []
    if effective_state != "any":
        where.append(GraphEdge.effective_state == effective_state)
    if node_id:
        sides = []
        if direction in ("out", "both"):
            sides.append(GraphEdge.source_node_id == node_id)
        if direction in ("in", "both"):
            sides.append(GraphEdge.target_node_id == node_id)
        where.append(or_(*sides) if sides else literal(False))
    where.extend(_list_filters(predicates, origins))
    if since:
        where.append(GraphEdge.updated_at.is_not(None) & (GraphEdge.updated_at >= since))
    if until:
        where.append(GraphEdge.updated_at.is_not(None) & (GraphEdge.updated_at <= until))
    if not include_deprecated:
        where.append(
            ~exists(
                select(1).where(
                    DocsMeta.status == "deprecated",
                    or_(
                        GraphEdge.source_node_id == func.concat(literal("doc:"), DocsMeta.doc_id),
                        GraphEdge.target_node_id == func.concat(literal("doc:"), DocsMeta.doc_id),
                    ),
                )
            )
        )

    stmt = select(GraphEdge).where(*where).order_by(GraphEdge.edge_id)
    if not actor_id:
        stmt = stmt.limit(limit + 1)
    rows = session.execute(stmt).scalars().all()

    matched_rows: list[tuple[GraphEdge, dict[str, Any]]] = []
    for row in rows:
        edge_data = json.loads(row.edge_json)
        edge_data["origins"] = canonicalize_origins(edge_data.get("origins") or [])
        if actor_id and (edge_data.get("actor") or {}).get("actor_id") != actor_id:
            continue
        matched_rows.append((row, edge_data))

    truncated = len(matched_rows) > limit
    matched_rows = matched_rows[:limit]
    evidence_by_edge = _evidence_by_edge(session, [str(row.edge_id) for row, _ in matched_rows])
    result: list[dict[str, Any]] = []
    for row, edge_data in matched_rows:
        evidence = evidence_by_edge.get(str(row.edge_id), [])
        if origins:
            evidence = [item for item in evidence if item.get("origin") in origins]
        result.append({**edge_data, "evidence": evidence})
    return {"edges": result, "truncated": truncated, "degraded_sources": []}


def _path_adjacency(
    session: Session,
    *,
    start_node_id: str,
    predicates: list[str] | None,
    origins: list[str] | None,
    direction: str,
    depth_limit: int,
    include_deprecated: bool = False,
) -> dict[str, list[tuple[str, Any, bool]]]:
    """Load the edges a traversal from ``start_node_id`` can reach within ``depth_limit``.

    Nodes are expanded level by level through the indexed endpoint columns, so the
    cost follows the queried neighbourhood instead of the size of the graph. Each
    adjacency entry is ``(next_node, edge_row, traversed_reverse)``.
    """
    where: list[Any] = [GraphEdge.effective_state == "active"]
    if not include_deprecated:
        where.append(
            ~exists(
                select(1).where(
                    DocsMeta.status == "deprecated",
                    or_(
                        GraphEdge.source_node_id == func.concat(literal("doc:"), DocsMeta.doc_id),
                        GraphEdge.target_node_id == func.concat(literal("doc:"), DocsMeta.doc_id),
                    ),
                )
            )
        )
    where.extend(_list_filters(predicates, origins))

    reached = {start_node_id}
    expanded: set[str] = set()
    seen_edges: set[str] = set()
    adjacency: dict[str, list[tuple[str, Any, bool]]] = {}
    for _ in range(depth_limit):
        frontier = sorted(reached - expanded)
        if not frontier:
            break
        expanded.update(frontier)
        level_rows: list[GraphEdge] = []
        for batch in chunked(frontier):
            side_conds = []
            if direction in ("out", "both"):
                side_conds.append(GraphEdge.source_node_id.in_(batch))
            if direction in ("in", "both"):
                side_conds.append(GraphEdge.target_node_id.in_(batch))
            level_rows.extend(
                session.execute(
                    select(GraphEdge).where(*where, or_(*side_conds)).order_by(GraphEdge.edge_id)
                ).scalars().all()
            )
        new_nodes: set[str] = set()
        for row in sorted(level_rows, key=lambda item: str(item.edge_id)):
            eid = str(row.edge_id)
            if eid in seen_edges:
                continue
            seen_edges.add(eid)
            row_dict = {
                "edge_id": eid,
                "source_node_id": str(row.source_node_id),
                "predicate": str(row.predicate),
                "target_node_id": str(row.target_node_id),
                "edge_json": row.edge_json,
            }
            source, target = row_dict["source_node_id"], row_dict["target_node_id"]
            if direction in ("out", "both"):
                adjacency.setdefault(source, []).append((target, row_dict, False))
            if direction in ("in", "both"):
                adjacency.setdefault(target, []).append((source, row_dict, True))
            new_nodes.update((source, target))
        if new_nodes <= reached:
            break
        reached |= new_nodes
    # Entries for one node arrive from different levels; traversal order stays by edge ID.
    for entries in adjacency.values():
        entries.sort(key=lambda entry: str(entry[1]["edge_id"]))
    return adjacency


def query_paths(
    session: Session,
    *,
    start_node_id: str,
    predicates: list[str] | None = None,
    origins: list[str] | None = None,
    direction: str = "out",
    max_depth: int = 3,
    budget: int = 500,
    include_deprecated: bool = False,
) -> dict[str, Any]:
    """Run a bounded breadth-first traversal and return evidence-bearing paths.

    ``budget`` is the number of paths returned, shortest first. ``truncated`` is set
    when that number is reached: whether more paths exist is then unknown, so the
    caller is told the list may be short. The depth bound is not a truncation.
    """
    require_graph_projection_ready(session)
    validate_graph_query(direction=direction)
    depth_limit = max(1, min(int(max_depth), 6))
    budget_limit = max(1, min(int(budget), 5000))
    adjacency = _path_adjacency(
        session,
        start_node_id=start_node_id,
        predicates=predicates,
        origins=origins,
        direction=direction,
        depth_limit=depth_limit,
        include_deprecated=include_deprecated,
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

    evidence_by_edge = _evidence_by_edge(session, [str(row["edge_id"]) for _, refs in found for row, _ in refs])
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


def migrate_legacy_relations(
    root: Path,
    *,
    drop_legacy_drafts: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Strip legacy ``status`` fields (and optionally ``status=='draft'`` entries) from doc.meta.json relations[]."""
    from kb_cli.core.paths import docs_dir

    docs_root = docs_dir(root)
    scanned_docs = 0
    modified_docs = 0
    stripped_status_count = 0
    dropped_draft_count = 0
    details: list[dict[str, Any]] = []

    if not docs_root.is_dir():
        return {
            "dry_run": dry_run,
            "drop_legacy_drafts": drop_legacy_drafts,
            "scanned_docs": 0,
            "modified_docs": 0,
            "stripped_status_count": 0,
            "dropped_draft_count": 0,
            "details": [],
        }

    for meta_path in sorted(docs_root.glob("*/*/*/doc.meta.json")):
        scanned_docs += 1
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rels = meta.get("relations")
        if not isinstance(rels, list) or not rels:
            continue

        new_rels: list[dict[str, Any]] = []
        doc_stripped = 0
        doc_dropped = 0
        changed = False
        for rel in rels:
            if not isinstance(rel, dict):
                continue
            status_val = rel.get("status")
            if drop_legacy_drafts and status_val == "draft":
                doc_dropped += 1
                changed = True
                continue
            if "status" in rel:
                cleaned = {k: v for k, v in rel.items() if k != "status"}
                new_rels.append(cleaned)
                doc_stripped += 1
                changed = True
            else:
                new_rels.append(rel)

        if changed:
            modified_docs += 1
            stripped_status_count += doc_stripped
            dropped_draft_count += doc_dropped
            did = str(meta.get("doc_id") or meta_path.parent.name)
            details.append(
                {
                    "doc_id": did,
                    "stripped_status": doc_stripped,
                    "dropped_drafts": doc_dropped,
                }
            )
            if not dry_run:
                meta["relations"] = new_rels
                atomic_write_json(meta_path, meta)

    return {
        "dry_run": dry_run,
        "drop_legacy_drafts": drop_legacy_drafts,
        "scanned_docs": scanned_docs,
        "modified_docs": modified_docs,
        "stripped_status_count": stripped_status_count,
        "dropped_draft_count": dropped_draft_count,
        "details": details,
    }


def _check_doc_not_deprecated(meta: dict[str, Any], doc_id: str) -> None:
    if (meta.get("governance") or {}).get("status") == "deprecated":
        raise KBError(
            code="DOC_DEPRECATED",
            message=f"Document '{doc_id}' is deprecated and cannot participate in new or edited relations.",
            exit_code=EXIT_ERROR,
        )


def _check_doc_revision(meta: dict[str, Any], expected_revision: int | None) -> int:
    revision = int((meta.get("governance") or {}).get("revision", 1))
    if expected_revision is None:
        raise KBError(
            code="REVISION_REQUIRED",
            message="expected_revision is required when the edge source is a document.",
            exit_code=EXIT_ERROR,
        )
    if expected_revision != revision:
        raise KBError(
            code="REVISION_MISMATCH",
            message="The document changed since it was read.",
            exit_code=EXIT_ERROR,
            details={"current_revision": revision},
        )
    return revision


def _refresh_index_or_pending(root: Path, *, doc_id: str | None) -> None:
    from kb_cli.core.search.index import run_index

    try:
        run_index(root, doc_id=doc_id, rebuild=False)
    except KBError:
        raise
    except Exception as exc:
        raise KBError(
            code="GRAPH_PROJECTION_PENDING",
            message=f"Mutation persisted, but index projection refresh failed ({exc}). Run 'kb-cli index'.",
            exit_code=EXIT_ERROR,
        ) from exc


def mutate_knowledge_edge(
    root: Path,
    *,
    action: str,
    edge_id: str | None = None,
    source_doc_id: str | None = None,
    target_doc_id: str | None = None,
    predicate: str | None = None,
    expected_revision: int | None = None,
    note: str | None = None,
    reason: str | None = None,
    actor: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Mutate a graph edge using ``add``, ``edit``, or ``delete`` under ``LOCK_EX``."""
    from kb_cli.core.db import open_index_db
    from kb_cli.core.search.index import run_index

    if action not in {"add", "edit", "delete"}:
        raise KBError(
            code="INVALID_ACTION",
            message="Action must be add, edit, or delete.",
            exit_code=EXIT_ERROR,
        )

    actor_info = actor or {
        "actor_id": "local-cli",
        "actor_kind": "local_account",
        "identity_source": "cli",
    }

    with workspace_lock(root, exclusive=True):
        # Refuse damaged exclusion store before any projection or metadata write.
        reviews = load_edge_reviews(root)

        if not edge_id:
            if not source_doc_id or not target_doc_id or not predicate:
                raise KBError(
                    code="INVALID_RELATION",
                    message="Provide an edge_id or source_doc_id, predicate, and target_doc_id.",
                    exit_code=EXIT_ERROR,
                )
            if source_doc_id == target_doc_id:
                raise KBError(
                    code="INVALID_RELATION",
                    message="Cannot link a document to itself.",
                    exit_code=EXIT_ERROR,
                )
            edge_id = stable_edge_id(source_doc_id, predicate, target_doc_id)

        conn, _gen = open_index_db(root)
        try:
            projection_pending = graph_projection_is_pending(conn)
        finally:
            conn.close()
        if projection_pending:
            try:
                run_index(root, rebuild=False)
            except Exception as exc:
                raise KBError(
                    code="GRAPH_PROJECTION_PENDING",
                    message="Knowledge graph projection is pending. Run 'kb-cli index' first.",
                    exit_code=EXIT_ERROR,
                ) from exc

        session, _gen = open_index_db(root)
        try:
            edge_json_val = session.execute(
                select(GraphEdge.edge_json).where(GraphEdge.edge_id == edge_id)
            ).scalar_one_or_none()
            current_edge = json.loads(edge_json_val) if edge_json_val else None
        finally:
            session.close()

        if current_edge and predicate and current_edge.get("predicate") != predicate:
            raise KBError(
                code="EDGE_PREDICATE_MISMATCH",
                message="Predicate does not match the selected edge.",
                exit_code=EXIT_ERROR,
            )

        eff_predicate = str(current_edge["predicate"]) if current_edge else str(predicate or "")

        if action in {"add", "edit"}:
            if eff_predicate not in VALID_RELATION_TYPES:
                raise KBError(
                    code="INVALID_RELATION_TYPE",
                    message=f"Invalid predicate '{eff_predicate}'.",
                    exit_code=EXIT_ERROR,
                )
            if action == "edit" and current_edge is None:
                raise KBError(
                    code="EDGE_NOT_FOUND",
                    message="Relationship edge was not found.",
                    exit_code=EXIT_ERROR,
                )
            src_node = str(current_edge["source_node_id"]) if current_edge else f"doc:{source_doc_id}"
            tgt_node = str(current_edge["target_node_id"]) if current_edge else f"doc:{target_doc_id}"
            src_did = src_node.removeprefix("doc:") if src_node.startswith("doc:") else None
            tgt_did = tgt_node.removeprefix("doc:") if tgt_node.startswith("doc:") else None
            src_dir = find_doc_dir(root, src_did) if src_did else None
            tgt_dir = find_doc_dir(root, tgt_did) if tgt_did else None
            if not src_dir or not tgt_dir or not src_did or not tgt_did:
                raise KBError(
                    code="DOC_NOT_FOUND",
                    message="Adding or editing editorial relations requires two existing document endpoints.",
                    exit_code=EXIT_ERROR,
                )

            src_meta_path = src_dir / "doc.meta.json"
            tgt_meta_path = tgt_dir / "doc.meta.json"
            src_meta = json.loads(src_meta_path.read_text(encoding="utf-8"))
            tgt_meta = json.loads(tgt_meta_path.read_text(encoding="utf-8"))
            _check_doc_not_deprecated(src_meta, src_did)
            _check_doc_not_deprecated(tgt_meta, tgt_did)
            revision = _check_doc_revision(src_meta, expected_revision)

            relations = list(src_meta.get("relations") or [])
            match = next(
                (
                    item
                    for item in relations
                    if isinstance(item, dict)
                    and item.get("type") == eff_predicate
                    and item.get("target_doc_id") == tgt_did
                ),
                None,
            )
            if action == "edit" and match is None:
                raise KBError(
                    code="EDGE_NOT_FOUND",
                    message="Editorial relation entry was not found in source doc.meta.json.",
                    exit_code=EXIT_ERROR,
                )

            changed = False
            if match is None:
                entry: dict[str, Any] = {"type": eff_predicate, "target_doc_id": tgt_did}
                if note is not None:
                    entry["note"] = note
                relations.append(entry)
                changed = True
            else:
                if "status" in match:
                    match.pop("status", None)
                    changed = True
                if note is not None and match.get("note") != note:
                    match["note"] = note
                    changed = True

            if changed:
                src_meta["relations"] = relations
                gov = src_meta.setdefault("governance", {})
                gov["revision"] = revision + 1
                gov["updated_at"] = utc_now_iso()
                atomic_write_json(src_meta_path, src_meta)
                revision += 1

            if action == "add":
                clear_edge_review(root, edge_id)

            _refresh_index_or_pending(root, doc_id=src_did if changed else None)
            return {"ok": True, "edge_id": edge_id, "revision": revision}

        # action == "delete"
        existing_review = reviews.get(edge_id)
        if current_edge is None and existing_review is None:
            raise KBError(
                code="EDGE_NOT_FOUND",
                message="Relationship edge was not found.",
                exit_code=EXIT_ERROR,
            )

        src_node = str(current_edge["source_node_id"]) if current_edge else (f"doc:{source_doc_id}" if source_doc_id else "")
        tgt_node = str(current_edge["target_node_id"]) if current_edge else (f"doc:{target_doc_id}" if target_doc_id else "")
        src_did = src_node.removeprefix("doc:") if src_node.startswith("doc:") else None
        tgt_did = tgt_node.removeprefix("doc:") if tgt_node.startswith("doc:") else None
        src_dir = find_doc_dir(root, src_did) if src_did else None

        if current_edge is None:
            # Already excluded in kb/edge-reviews.json; check if mixed-edge cleanup in relations[] is still pending.
            revision: int | None = None
            metadata_changed = False
            if src_did and src_dir and tgt_did and eff_predicate:
                src_meta_path = src_dir / "doc.meta.json"
                src_meta = json.loads(src_meta_path.read_text(encoding="utf-8"))
                relations = list(src_meta.get("relations") or [])
                remaining = [
                    item
                    for item in relations
                    if not (
                        isinstance(item, dict)
                        and item.get("type") == eff_predicate
                        and item.get("target_doc_id") == tgt_did
                    )
                ]
                if len(remaining) != len(relations):
                    revision = _check_doc_revision(src_meta, expected_revision) + 1
                    src_meta["relations"] = remaining
                    gov = src_meta.setdefault("governance", {})
                    gov["revision"] = revision
                    gov["updated_at"] = utc_now_iso()
                    atomic_write_json(src_meta_path, src_meta)
                    metadata_changed = True
                else:
                    revision = int((src_meta.get("governance") or {}).get("revision", 1))
            if metadata_changed:
                _refresh_index_or_pending(root, doc_id=src_did)
            return {"ok": True, "edge_id": edge_id, "revision": revision, "deleted": True}

        # current_edge exists in graph_edges
        revision = None
        src_meta_path: Path | None = None
        src_meta: dict[str, Any] = {}
        if src_did and src_dir:
            src_meta_path = src_dir / "doc.meta.json"
            src_meta = json.loads(src_meta_path.read_text(encoding="utf-8"))
            revision = _check_doc_revision(src_meta, expected_revision)

        origins = canonicalize_origins(current_edge.get("origins") or [])
        has_metadata = "metadata" in origins
        has_machine = any(o != "metadata" for o in origins)
        metadata_changed = False

        if has_machine:
            # Mixed edge or pure machine edge: persist exclusion first.
            save_edge_review(root, edge_id, review_state="rejected", actor=actor_info, reason=reason)

        if has_metadata and src_meta_path and tgt_did:
            relations = list(src_meta.get("relations") or [])
            remaining = [
                item
                for item in relations
                if not (
                    isinstance(item, dict)
                    and item.get("type") == eff_predicate
                    and item.get("target_doc_id") == tgt_did
                )
            ]
            if len(remaining) != len(relations):
                revision = int((src_meta.get("governance") or {}).get("revision", 1)) + 1
                src_meta["relations"] = remaining
                gov = src_meta.setdefault("governance", {})
                gov["revision"] = revision
                gov["updated_at"] = utc_now_iso()
                atomic_write_json(src_meta_path, src_meta)
                metadata_changed = True

        _refresh_index_or_pending(root, doc_id=src_did if metadata_changed else None)
        return {"ok": True, "edge_id": edge_id, "revision": revision, "deleted": True}


def _loads_str_list(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in data] if isinstance(data, list) else []


def _select_graph_doc_nodes(
    session: Session,
    *,
    category: str | None,
    scenario: str | None,
    tags: list[str],
    query: str | None,
    limit: int | None,
) -> tuple[list[dict[str, Any]], int]:
    conds: list[Any] = [DocsMeta.status != "deprecated"]
    if category:
        conds.append(DocsMeta.category == category)
    if scenario:
        conds.append(DocsMeta.scenario == scenario)
    if tags:
        lower_tags = [t.lower() for t in tags]
        conds.append(
            DocsMeta.doc_id.in_(
                select(DocTag.doc_id)
                .where(DocTag.tag_lower.in_(lower_tags))
                .group_by(DocTag.doc_id)
                .having(func.count(func.distinct(DocTag.tag_lower)) == len(set(lower_tags)))
            )
        )
    if query:
        like = f"%{query.lower()}%"
        conds.append(
            or_(
                func.lower(DocsMeta.title).like(like),
                func.lower(DocsMeta.doc_id).like(like),
                func.lower(DocsMeta.summary).like(like),
            )
        )

    stmt = (
        select(
            DocsMeta.doc_id,
            DocsMeta.title,
            DocsMeta.category,
            DocsMeta.scenario,
            DocsMeta.status,
            DocsMeta.updated_at,
        )
        .where(*conds)
        .order_by(DocsMeta.graph_degree.desc(), DocsMeta.updated_at.desc(), DocsMeta.doc_id)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = session.execute(stmt).mappings().all()
    # A window COUNT() would force a full scan+sort; skip the extra query when the page is not full.
    total = (
        int(session.execute(select(func.count()).select_from(DocsMeta).where(*conds)).scalar_one())
        if limit is not None and len(rows) >= limit
        else len(rows)
    )
    nodes = [
        {
            "id": f"doc:{row['doc_id']}",
            "kind": "doc",
            "label": row["title"] or row["doc_id"],
            "group": row["category"],
            "degree": 0,
            "meta": {
                "doc_id": row["doc_id"],
                "category": row["category"],
                "scenario": row["scenario"],
                "status": row["status"],
            },
        }
        for row in rows
    ]
    return nodes, total


def _select_graph_symbol_nodes(
    session: Session,
    *,
    repo_id: str | None,
    lang: str | None,
    kinds: list[str],
    query: str | None,
    limit: int | None,
) -> tuple[list[dict[str, Any]], int]:
    conds: list[Any] = [
        or_(
            CodeSymbol.doc_id.is_(None),
            func.coalesce(DocsMeta.status, "draft") != "deprecated",
        )
    ]
    if repo_id:
        conds.append(CodeSymbol.repo_id == repo_id)
    if lang:
        conds.append(CodeSymbol.lang == lang)
    if kinds:
        conds.append(CodeSymbol.kind.in_(kinds))
    if query:
        like = f"%{query.lower()}%"
        conds.append(
            or_(
                func.lower(CodeSymbol.name).like(like),
                func.lower(CodeSymbol.qualified_name).like(like),
                func.lower(CodeSymbol.file_path).like(like),
            )
        )

    stmt = (
        select(
            CodeSymbol.symbol_id,
            CodeSymbol.doc_id,
            CodeSymbol.repo_id,
            CodeSymbol.lang,
            CodeSymbol.kind,
            CodeSymbol.name,
            CodeSymbol.qualified_name,
            CodeSymbol.file_path,
            CodeSymbol.start_line,
        )
        .outerjoin(DocsMeta, DocsMeta.doc_id == CodeSymbol.doc_id)
        .where(*conds)
        .order_by(CodeSymbol.graph_degree.desc(), CodeSymbol.qualified_name, CodeSymbol.symbol_id)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = session.execute(stmt).mappings().all()
    total = (
        int(
            session.execute(
                select(func.count())
                .select_from(CodeSymbol)
                .outerjoin(DocsMeta, DocsMeta.doc_id == CodeSymbol.doc_id)
                .where(*conds)
            ).scalar_one()
        )
        if limit is not None and len(rows) >= limit
        else len(rows)
    )
    nodes = [
        {
            "id": f"sym:{row['symbol_id']}",
            "kind": "symbol",
            "label": row["name"] or row["qualified_name"],
            "group": row["kind"],
            "degree": 0,
            "meta": {
                "doc_id": row["doc_id"],
                "repo_id": row["repo_id"],
                "lang": row["lang"],
                "qualified_name": row["qualified_name"],
                "file_path": row["file_path"],
                "start_line": row["start_line"],
            },
        }
        for row in rows
    ]
    return nodes, total


def _apply_graph_quota(
    doc_nodes: list[dict[str, Any]],
    symbol_nodes: list[dict[str, Any]],
    limit: int | None,
    scope: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    if limit is None:
        if scope in ("docs", "doc"):
            return doc_nodes, [], False
        if scope == "code":
            return [], symbol_nodes, False
        return doc_nodes, symbol_nodes, False
    if scope in ("docs", "doc"):
        return doc_nodes[:limit], [], len(doc_nodes) > limit
    if scope == "code":
        return [], symbol_nodes[:limit], len(symbol_nodes) > limit
    total = len(doc_nodes) + len(symbol_nodes)
    if total <= limit:
        return doc_nodes, symbol_nodes, False
    doc_quota = round(limit * len(doc_nodes) / total)
    if doc_nodes:
        doc_quota = max(1, doc_quota)
    doc_quota = min(doc_quota, len(doc_nodes))
    symbol_quota = limit - doc_quota
    if symbol_quota > len(symbol_nodes):
        doc_quota = min(len(doc_nodes), doc_quota + symbol_quota - len(symbol_nodes))
        symbol_quota = len(symbol_nodes)
    return doc_nodes[:doc_quota], symbol_nodes[:symbol_quota], True


def _query_graph_view_edges(
    session: Session,
    *,
    node_index: dict[str, int],
    scope: str,
    relation_types: set[str],
    edge_types: set[str],
) -> tuple[list[str], list[str], list[list[int]], int, int]:
    """Query active graph_edges and pack into dictionary-encoded tuples."""
    if not node_index:
        return [], [], [], 0, 0
    node_list = sorted(node_index)
    rows = []
    for batch in chunked(node_list):
        rows.extend(
            session.execute(
                select(
                    GraphEdge.edge_id,
                    GraphEdge.source_node_id,
                    GraphEdge.target_node_id,
                    GraphEdge.predicate,
                    GraphEdge.origins_json,
                ).where(
                    GraphEdge.effective_state == "active",
                    GraphEdge.source_node_id.in_(batch),
                )
            ).all()
        )

    edge_type_list: list[str] = []
    edge_type_idx: dict[str, int] = {}
    origin_list: list[str] = []
    origin_idx: dict[str, int] = {}
    origins_cache: dict[str, str] = {}
    packed_edges: list[list[int]] = []
    doc_edges = 0
    code_edges = 0

    for _eid, src_raw, tgt_raw, pred_raw, origins_raw in sorted(rows, key=lambda r: str(r[0])):
        src = str(src_raw)
        tgt = str(tgt_raw)
        ti = node_index.get(tgt)
        if ti is None:
            continue
        si = node_index[src]
        pred = str(pred_raw)
        is_doc_edge = src.startswith("doc:") and tgt.startswith("doc:")
        is_declares = src.startswith("doc:") and tgt.startswith("sym:") and pred == "declares"
        is_code_edge = src.startswith("sym:") and tgt.startswith("sym:")

        if is_doc_edge:
            if scope == "code":
                continue
            if relation_types and pred not in relation_types:
                continue
            scope_bit = 0
            doc_edges += 1
        elif is_declares:
            if scope != "all":
                continue
            scope_bit = 1
            code_edges += 1
        elif is_code_edge:
            if scope in ("docs", "doc"):
                continue
            if edge_types and pred not in edge_types:
                continue
            scope_bit = 1
            code_edges += 1
        else:
            continue

        edge_scope = "doc" if scope_bit == 0 else "code"
        o_key = f"{edge_scope}:{origins_raw or ''}"
        primary_origin = origins_cache.get(o_key)
        if primary_origin is None:
            origins = canonicalize_origins(_loads_str_list(origins_raw))
            primary_origin = (
                "metadata"
                if "metadata" in origins
                else (origins[0] if origins else ("ast" if edge_scope == "code" else "metadata"))
            )
            origins_cache[o_key] = primary_origin

        t_code = edge_type_idx.get(pred)
        if t_code is None:
            t_code = len(edge_type_list)
            edge_type_idx[pred] = t_code
            edge_type_list.append(pred)

        o_code = origin_idx.get(primary_origin)
        if o_code is None:
            o_code = len(origin_list)
            origin_idx[primary_origin] = o_code
            origin_list.append(primary_origin)

        packed_edges.append([si, ti, t_code, scope_bit, o_code])

    return edge_type_list, origin_list, packed_edges, doc_edges, code_edges


def _graph_view_facets(session: Session) -> dict[str, Any]:
    """Return facet lists, preferring the copy cached in ``index_meta`` at projection time."""
    cached = session.execute(
        select(IndexMeta.value).where(IndexMeta.key == GRAPH_FACETS_KEY)
    ).scalar_one_or_none()
    if cached:
        try:
            data = json.loads(cached)
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            return data
    return compute_graph_facets(session)


def compute_graph_facets(session: Session) -> dict[str, Any]:
    return {
        "categories": [
            str(v)
            for v in session.execute(
                select(DocsMeta.category).distinct().where(DocsMeta.status != "deprecated").order_by(DocsMeta.category)
            ).scalars().all()
            if v
        ],
        "scenarios": [
            str(v)
            for v in session.execute(
                select(DocsMeta.scenario).distinct().where(DocsMeta.status != "deprecated").order_by(DocsMeta.scenario)
            ).scalars().all()
            if v
        ],
        "relation_types": [
            str(v)
            for v in session.execute(
                select(GraphEdge.predicate)
                .distinct()
                .where(
                    GraphEdge.effective_state == "active",
                    GraphEdge.source_node_id.like("doc:%"),
                    GraphEdge.target_node_id.like("doc:%"),
                )
                .order_by(GraphEdge.predicate)
            ).scalars().all()
            if v
        ],
        "symbol_kinds": [
            str(v)
            for v in session.execute(select(CodeSymbol.kind).distinct().order_by(CodeSymbol.kind)).scalars().all()
            if v
        ],
        "langs": [
            str(v)
            for v in session.execute(select(CodeSymbol.lang).distinct().order_by(CodeSymbol.lang)).scalars().all()
            if v
        ],
        "repos": [
            str(v)
            for v in session.execute(select(CodeSymbol.repo_id).distinct().order_by(CodeSymbol.repo_id)).scalars().all()
            if v
        ],
        "tags": [
            str(v)
            for v in session.execute(
                select(func.min(DocTag.tag))
                .group_by(DocTag.tag_lower)
                .order_by(func.count().desc(), func.min(DocTag.tag))
                .limit(80)
            ).scalars().all()
            if v
        ],
    }


def build_graph_view(
    session: Session,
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
    limit: int | None = 1000,
) -> dict[str, Any]:
    """Build filtered GraphView payload exclusively from graph_edges and docs_meta."""
    require_graph_projection_ready(session)
    doc_nodes: list[dict[str, Any]] = []
    symbol_nodes: list[dict[str, Any]] = []
    doc_total = 0
    sym_total = 0
    fetch_limit = None if limit is None else limit + 1

    if scope in ("all", "docs", "doc"):
        doc_nodes, doc_total = _select_graph_doc_nodes(
            session,
            category=category,
            scenario=scenario,
            tags=tags or [],
            query=query,
            limit=fetch_limit,
        )
    if scope in ("all", "code"):
        symbol_nodes, sym_total = _select_graph_symbol_nodes(
            session,
            repo_id=repo_id,
            lang=lang,
            kinds=symbol_kinds or [],
            query=query,
            limit=fetch_limit,
        )

    doc_nodes, symbol_nodes, truncated = _apply_graph_quota(doc_nodes, symbol_nodes, limit, scope)
    nodes = doc_nodes + symbol_nodes
    node_index = {n["id"]: i for i, n in enumerate(nodes)}
    edge_type_list, edge_origin_list, edges, doc_edges, code_edges = _query_graph_view_edges(
        session,
        node_index=node_index,
        scope=scope,
        relation_types=set(relation_types or []),
        edge_types=set(edge_types or []),
    )

    degrees = [0] * len(nodes)
    for row in edges:
        degrees[row[0]] += 1
        degrees[row[1]] += 1
    for i, node in enumerate(nodes):
        node["degree"] = degrees[i]

    warning = edge_reviews_warning(session)
    ast_ready = bool(session.execute(select(CodeSymbol.symbol_id).limit(1)).first())
    reported_limit = 0 if limit is None else limit
    return {
        "index_ready": True,
        "ast_ready": ast_ready,
        "scope": scope,
        "limit": reported_limit,
        "truncated": truncated,
        "nodes": nodes,
        "edge_types": edge_type_list,
        "edge_origins": edge_origin_list,
        "edges": edges,
        "stats": {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "doc_nodes": len(doc_nodes),
            "symbol_nodes": len(symbol_nodes),
            "doc_edges": doc_edges,
            "code_edges": code_edges,
            "isolated_nodes": sum(1 for d in degrees if d == 0),
            "total_doc_candidates": doc_total,
            "total_symbol_candidates": sym_total,
            "total_nodes": doc_total + sym_total,
            "loaded_nodes": len(nodes),
            "edges": len(edges),
            "truncated": truncated,
            "limit": reported_limit,
        },
        "facets": _graph_view_facets(session),
        "warnings": [warning] if warning else [],
    }
