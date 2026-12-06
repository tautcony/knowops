"""Transactional SQLite index (7 tables), catalog.json export, and repo-scoped CodeGraph rebuild."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from dataclasses import asdict

from kb_cli.core.config import load_taxonomy
from kb_cli.core.db import ensure_index_schema, index_db_file, migrate_index_db_in_tx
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
    strip_extraction_section,
)
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.search.markdown_links import (
    markdown_link_targets,
    refresh_markdown_relations_in_tx,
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
    return root / "kb" / "index" / "catalog.json"


def get_generation_id(root: Path) -> int | None:
    db_path = index_db_path(root)
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(str(db_path))
        cur = conn.execute("SELECT value FROM index_meta WHERE key = 'generation_id'")
        row = cur.fetchone()
        conn.close()
        return int(row[0]) if row else None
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


def _compute_llm_processing_state(meta: dict[str, Any], md_text: str | None = None, doc_dir: Path | None = None) -> str:
    return compute_llm_processing_state(meta, md_text, doc_dir=doc_dir)


def _upsert_doc_in_tx(
    conn: sqlite3.Connection,
    ddir: Path,
    *,
    taxonomy: dict[str, Any] | None = None,
    ast_tags: list[str] | None = None,
) -> None:
    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    did = meta["doc_id"]
    rel_doc_path = ddir.relative_to(ddir.parents[4]).as_posix()  # kb/docs/<cat>/<scn>/<doc_id>

    effective = effective_tags(meta, taxonomy, ast_tags=ast_tags)
    merged_tags = [item["tag"] for item in effective]
    curated = meta.get("curated") or {}
    entities = list(meta.get("entities") or [])
    gov = meta.get("governance") or {}
    src = meta.get("source") or {}
    md_path = ddir / "doc.md"
    md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
    llm_state = _compute_llm_processing_state(meta, md_text, doc_dir=ddir)
    base_md = None
    if md_text is not None:
        base_md, _inline = strip_extraction_section(md_text)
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

    conn.execute(
        """
        INSERT INTO docs_meta (
            doc_id, path, title, category, scenario, summary, tag_type,
            tags_json, entities_json, owner, status, revision, update_state,
            source_id, source_type, source_key, content_hash, curated_notes,
            llm_processing_state, base_fingerprint, source_file_path, markdown_links_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(doc_id) DO UPDATE SET
            path=excluded.path,
            title=excluded.title,
            category=excluded.category,
            scenario=excluded.scenario,
            summary=excluded.summary,
            tag_type=excluded.tag_type,
            tags_json=excluded.tags_json,
            entities_json=excluded.entities_json,
            owner=excluded.owner,
            status=excluded.status,
            revision=excluded.revision,
            update_state=excluded.update_state,
            source_id=excluded.source_id,
            source_type=excluded.source_type,
            source_key=excluded.source_key,
            content_hash=excluded.content_hash,
            curated_notes=excluded.curated_notes,
            llm_processing_state=excluded.llm_processing_state,
            base_fingerprint=excluded.base_fingerprint,
            source_file_path=excluded.source_file_path,
            markdown_links_json=excluded.markdown_links_json,
            updated_at=excluded.updated_at
        """,
        (
            did,
            rel_doc_path,
            meta["title"],
            meta["category"],
            meta["scenario"],
            meta["summary"],
            meta.get("tag_type"),
            json.dumps(merged_tags, ensure_ascii=False),
            json.dumps(entities, ensure_ascii=False),
            gov.get("owner"),
            gov.get("status", "draft"),
            int(gov.get("revision", 1)),
            gov.get("update_state", "synced"),
            src["source_id"],
            src["source_type"],
            src["source_key"],
            src["content_hash"],
            curated.get("notes"),
            llm_state,
            base_fingerprint,
            file_path,
            json.dumps(link_targets, ensure_ascii=False),
            src.get("ingested_at") or utc_now_iso(),
        ),
    )

    conn.execute("DELETE FROM doc_reference_deps WHERE dependent_doc_id = ?", (did,))
    for reference in ((meta.get("extraction") or {}).get("last_applied") or {}).get("references") or []:
        if not isinstance(reference, dict):
            continue
        ref_doc_id = str(reference.get("doc_id") or "")
        if not ref_doc_id:
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO doc_reference_deps (dependent_doc_id, reference_doc_id, base_fingerprint)
            VALUES (?, ?, ?)
            """,
            (did, ref_doc_id, str(reference.get("base_fingerprint") or "")),
        )

    conn.execute("DELETE FROM doc_tags WHERE doc_id = ?", (did,))
    for item in effective:
        conn.execute(
            """
            INSERT INTO doc_tags (doc_id, tag, tag_lower, is_curated, namespace, origin, confidence)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                did,
                item["tag"],
                item["tag"].lower(),
                1 if item["origin"] == "curated" else 0,
                item["namespace"],
                item["origin"],
                item["confidence"],
            ),
        )

    conn.execute("DELETE FROM doc_entities WHERE doc_id = ?", (did,))
    for ent in entities:
        conn.execute(
            "INSERT OR IGNORE INTO doc_entities (doc_id, entity, entity_lower, entity_kind) VALUES (?, ?, ?, ?)",
            (did, ent, ent.lower(), _classify_entity_kind(ent)),
        )

    conn.execute("DELETE FROM doc_relations WHERE source_doc_id = ?", (did,))
    for rel in meta.get("relations") or []:
        rel_status = str(rel.get("status") or "confirmed")
        conn.execute(
            "INSERT OR IGNORE INTO doc_relations (source_doc_id, relation_type, target_doc_id, note, status) VALUES (?, ?, ?, ?, ?)",
            (did, rel["type"], rel["target_doc_id"], rel.get("note"), rel_status),
        )


def _extract_code_from_doc_or_staging(root: Path, ddir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Load CodeGraph symbols/edges from staging or by re-parsing raw source / doc.md."""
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


def _build_symbol_lookup(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Build global cross-repo/cross-language symbol lookup tables from code_symbols."""
    by_qname: dict[str, str] = {}
    by_name: dict[str, list[str]] = {}
    for sym_id, name, qname in conn.execute("SELECT symbol_id, name, qualified_name FROM code_symbols").fetchall():
        by_qname[qname] = sym_id
        by_qname[qname.upper()] = sym_id
        by_name.setdefault(name, []).append(sym_id)
        by_name.setdefault(name.upper(), []).append(sym_id)
    return by_qname, by_name


def _resolve_edge_target(
    tname: str,
    edge_type: str,
    by_qname: dict[str, str],
    by_name: dict[str, list[str]],
) -> tuple[str | None, str]:
    """Resolve target_symbol_id and resolution_status across languages and repositories."""
    if edge_type not in _RESOLVABLE_EDGE_TYPES:
        return None, "unresolved"

    if edge_type == "imports":
        top_pkg = tname.split(".", 1)[0].strip()
        if top_pkg in sys.stdlib_module_names or tname.startswith("node:"):
            return None, "external"

    norm_path = tname.lstrip("./")
    for cand in (tname, tname.upper(), norm_path, norm_path.upper()):
        if cand in by_qname:
            return by_qname[cand], "resolved"

    # Suffix match for qualified names (e.g. Target.ping -> p.Target.ping, kb_cli.core.config <-> core.config)
    upper_tname = tname.upper()
    upper_dot = "." + upper_tname
    upper_slash = "/" + norm_path.upper()
    for qk, sym_id in by_qname.items():
        qu = qk.upper()
        if qu.endswith(upper_dot) or qu.endswith(upper_slash):
            return sym_id, "resolved"
        if edge_type == "imports" and upper_tname.endswith("." + qu):
            return sym_id, "resolved"

    short_name = norm_path.rsplit("/", 1)[-1] if "/" in norm_path else tname.split(".")[-1]
    candidates = by_name.get(short_name) or by_name.get(short_name.upper()) or []
    if candidates:
        return candidates[0], "resolved"

    return None, "unresolved"


def _insert_symbols_in_tx(conn: sqlite3.Connection, symbols: list[dict[str, Any]]) -> None:
    for sym in symbols:
        conn.execute(
            """
            INSERT OR REPLACE INTO code_symbols (
                symbol_id, doc_id, repo_id, commit_sha, file_path, lang, kind,
                name, qualified_name, signature, start_line, end_line
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sym["symbol_id"],
                sym.get("doc_id"),
                sym["repo_id"],
                sym["commit_sha"],
                sym["file_path"],
                sym["lang"],
                sym["kind"],
                sym["name"],
                sym["qualified_name"],
                sym.get("signature"),
                int(sym["start_line"]),
                int(sym["end_line"]),
            ),
        )


def _insert_edges_in_tx(
    conn: sqlite3.Connection,
    edges: list[dict[str, Any]],
    by_qname: dict[str, str],
    by_name: dict[str, list[str]],
) -> None:
    for edge in edges:
        target_sym_id = edge.get("target_symbol_id")
        res_status = edge.get("resolution_status", "unresolved")
        tname = edge["target_name"]
        if edge["edge_type"] in _RESOLVABLE_EDGE_TYPES and not target_sym_id:
            target_sym_id, res_status = _resolve_edge_target(tname, edge["edge_type"], by_qname, by_name)

        conn.execute(
            """
            INSERT OR REPLACE INTO code_edges (
                source_symbol_id, edge_type, target_symbol_id, target_name,
                resolution_status, commit_sha, file_path, line_no, col_no
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                edge["source_symbol_id"],
                edge["edge_type"],
                target_sym_id,
                tname,
                res_status,
                edge["commit_sha"],
                edge["file_path"],
                int(edge["line_no"]),
                int(edge.get("col_no", 0)),
            ),
        )


def _delete_doc_from_meta_in_tx(conn: sqlite3.Connection, did: str) -> None:
    conn.execute("DELETE FROM doc_relations WHERE source_doc_id = ?", (did,))
    conn.execute("DELETE FROM doc_entities WHERE doc_id = ?", (did,))
    conn.execute("DELETE FROM doc_tags WHERE doc_id = ?", (did,))
    conn.execute("DELETE FROM doc_reference_deps WHERE dependent_doc_id = ?", (did,))
    conn.execute(
        "DELETE FROM symbol_tags WHERE symbol_id IN (SELECT symbol_id FROM code_symbols WHERE doc_id = ?)",
        (did,),
    )
    conn.execute("DELETE FROM docs_meta WHERE doc_id = ?", (did,))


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
    """Derive symbol-level tags from symbol kind, parser hints, and CodeGraph edges."""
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
    conn: sqlite3.Connection,
    symbols: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    taxonomy: dict[str, Any] | None,
) -> dict[str, list[str]]:
    """Rewrite symbol_tags for the given symbols and return aggregated doc-level ast tags."""
    per_symbol = _derive_symbol_tags(symbols, edges, taxonomy)
    doc_tags: dict[str, list[str]] = {}
    for sym in symbols:
        sid = sym["symbol_id"]
        conn.execute("DELETE FROM symbol_tags WHERE symbol_id = ?", (sid,))
        for tag in per_symbol.get(sid, []):
            conn.execute(
                """
                INSERT OR REPLACE INTO symbol_tags (symbol_id, tag, tag_lower, namespace, origin)
                VALUES (?, ?, ?, ?, 'ast')
                """,
                (sid, tag, tag.lower(), tag_namespace(tag)),
            )
            doc_id = sym.get("doc_id")
            if doc_id:
                doc_tags.setdefault(doc_id, []).append(tag)
    return {did: dedupe(tags) for did, tags in doc_tags.items()}


def _symbol_tags_for_doc(conn: sqlite3.Connection, doc_id: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT DISTINCT st.tag
        FROM symbol_tags st
        JOIN code_symbols s ON s.symbol_id = st.symbol_id
        WHERE s.doc_id = ?
        """,
        (doc_id,),
    ).fetchall()
    return [r[0] for r in rows]


def _export_catalog(conn: sqlite3.Connection, root: Path, generation_id: int) -> None:
    cur = conn.execute(
        """
        SELECT doc_id, path, title, category, scenario, summary, tag_type,
               tags_json, entities_json, owner, status, revision, update_state,
               source_id, source_type, updated_at
        FROM docs_meta
        ORDER BY category, scenario, doc_id
        """
    )
    docs = []
    for row in cur.fetchall():
        docs.append(
            {
                "doc_id": row[0],
                "path": row[1],
                "title": row[2],
                "category": row[3],
                "scenario": row[4],
                "summary": row[5],
                "tag_type": row[6],
                "tags": json.loads(row[7]),
                "entities": json.loads(row[8]),
                "owner": row[9],
                "status": row[10],
                "revision": row[11],
                "update_state": row[12],
                "source_id": row[13],
                "source_type": row[14],
                "updated_at": row[15],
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
    conn: sqlite3.Connection,
    root: Path,
    changed_doc_ids: set[str],
) -> int:
    """Recompute derived extraction state for documents citing a changed/removed reference."""
    if not changed_doc_ids:
        return 0
    placeholders = ",".join("?" for _ in changed_doc_ids)
    changed_list = sorted(changed_doc_ids)
    dependents = [
        str(row[0])
        for row in conn.execute(
            f"""
            SELECT dependent_doc_id FROM doc_reference_deps WHERE reference_doc_id IN ({placeholders})
            UNION
            SELECT source_doc_id FROM doc_relations WHERE target_doc_id IN ({placeholders}) AND origin = 'metadata'
            UNION
            SELECT target_doc_id FROM doc_relations WHERE source_doc_id IN ({placeholders}) AND origin = 'metadata'
            """,
            changed_list * 3,
        ).fetchall()
    ]
    refreshed = 0
    for dependent_id in sorted(set(dependents)):
        row = conn.execute("SELECT path FROM docs_meta WHERE doc_id = ?", (dependent_id,)).fetchone()
        if not row:
            continue
        ddir = root / str(row[0])
        meta_path = ddir / "doc.meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            md_path = ddir / "doc.md"
            md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
            state = compute_llm_processing_state(meta, md_text, doc_dir=ddir)
        except Exception:
            continue
        conn.execute(
            "UPDATE docs_meta SET llm_processing_state = ? WHERE doc_id = ?",
            (state, dependent_id),
        )
        refreshed += 1
    return refreshed


def run_index(
    root: Path,
    *,
    doc_id: str | None = None,
    rebuild: bool = False,
    materialize_drafts: bool = True,
) -> dict[str, Any]:
    """Refresh or rebuild kb/index/index.sqlite and export matching catalog.json."""
    db_path = index_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    docs_root = root / "kb" / "docs"

    # Callers own the exclusive workspace lock. Migrate before opening the
    # projection transaction so its reader sees only the selected canonical map.
    migrate_legacy_edge_reviews(root)

    if doc_id:
        ddir = find_doc_dir(root, doc_id)
        if not ddir:
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)
        doc_dirs = [ddir]
    else:
        doc_dirs = sorted(p.parent for p in docs_root.glob("*/*/*/doc.meta.json")) if docs_root.is_dir() else []

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    review_warning: str | None = None
    try:
        ensure_index_schema(conn, root)
        conn.execute("BEGIN IMMEDIATE")
        migrate_index_db_in_tx(conn, root)

        cur = conn.execute("SELECT value FROM index_meta WHERE key = 'generation_id'")
        row = cur.fetchone()
        new_gen = (int(row[0]) + 1) if row else 1

        recomputed_edges = 0
        indexed_docs_count = 0
        taxonomy = load_taxonomy(root)
        ast_tags_by_doc: dict[str, list[str]] = {}

        if rebuild:
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('rebuild_state', 'in_progress')"
            )
            conn.execute("DELETE FROM doc_reference_deps")
            conn.execute("DELETE FROM doc_relations")
            conn.execute("DELETE FROM doc_entities")
            conn.execute("DELETE FROM doc_tags")
            conn.execute("DELETE FROM docs_meta")
            conn.execute("DELETE FROM symbol_tags")
            conn.execute("DELETE FROM code_edges")
            conn.execute("DELETE FROM code_symbols")

            all_syms: list[dict[str, Any]] = []
            all_edges: list[dict[str, Any]] = []
            for ddir in doc_dirs:
                meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
                if meta.get("category") == "code" and (meta.get("governance") or {}).get("status") != "deprecated":
                    syms, edgs, _ = _extract_code_from_doc_or_staging(root, ddir)
                    all_syms.extend(syms)
                    all_edges.extend(edgs)

            _insert_symbols_in_tx(conn, all_syms)
            by_qname, by_name = _build_symbol_lookup(conn)
            _insert_edges_in_tx(conn, all_edges, by_qname, by_name)
            recomputed_edges = len(all_edges)
            # Symbol tags must be written before doc tags so `origin='ast'` is accurate.
            ast_tags_by_doc = _replace_symbol_tags_in_tx(conn, all_syms, all_edges, taxonomy)

            for ddir in doc_dirs:
                _upsert_doc_in_tx(
                    conn,
                    ddir,
                    taxonomy=taxonomy,
                    ast_tags=ast_tags_by_doc.get(ddir.name),
                )
                indexed_docs_count += 1

            # Second pass: reference freshness is judged only after every committed
            # fingerprint is known, so traversal order cannot change the exported state.
            _refresh_reference_dependents(conn, root, {ddir.name for ddir in doc_dirs})
        else:
            existing_versions = {
                row[0]: tuple(row[1:])
                for row in conn.execute("SELECT doc_id, content_hash, status, source_key FROM docs_meta")
            }
            existing_fingerprints = {
                row[0]: (row[1], row[2])
                for row in conn.execute("SELECT doc_id, base_fingerprint, status FROM docs_meta")
            }
            disk_doc_ids = {ddir.name for ddir in doc_dirs}
            deleted_doc_ids = (
                [did for did in existing_versions if did not in disk_doc_ids] if doc_id is None else []
            )

            changed_code_dirs: list[Path] = []
            removed_code_doc_ids: set[str] = set(deleted_doc_ids)
            doc_metas: dict[str, dict[str, Any]] = {}

            for did in deleted_doc_ids:
                _delete_doc_from_meta_in_tx(conn, did)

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
                ph = ",".join("?" for _ in invalidated_doc_ids)
                old_sym_ids = [
                    r[0]
                    for r in conn.execute(
                        f"SELECT symbol_id FROM code_symbols WHERE doc_id IN ({ph})",
                        list(invalidated_doc_ids),
                    ).fetchall()
                ]
                if old_sym_ids:
                    sph = ",".join("?" for _ in old_sym_ids)
                    conn.execute(f"DELETE FROM symbol_tags WHERE symbol_id IN ({sph})", old_sym_ids)
                    conn.execute(f"DELETE FROM code_edges WHERE source_symbol_id IN ({sph})", old_sym_ids)
                conn.execute(f"DELETE FROM code_symbols WHERE doc_id IN ({ph})", list(invalidated_doc_ids))

                new_syms: list[dict[str, Any]] = []
                new_edges: list[dict[str, Any]] = []
                for ddir in changed_code_dirs:
                    syms, edgs, _ = _extract_code_from_doc_or_staging(root, ddir)
                    new_syms.extend(syms)
                    new_edges.extend(edgs)

                _insert_symbols_in_tx(conn, new_syms)
                by_qname, by_name = _build_symbol_lookup(conn)
                _insert_edges_in_tx(conn, new_edges, by_qname, by_name)
                recomputed_edges += len(new_edges)
                ast_tags_by_doc.update(_replace_symbol_tags_in_tx(conn, new_syms, new_edges, taxonomy))

                # Re-evaluate ONLY incoming edges that pointed to old_sym_ids or were unresolved
                edge_conds = ["resolution_status = 'unresolved'"]
                edge_params: list[Any] = []
                if old_sym_ids:
                    sph = ",".join("?" for _ in old_sym_ids)
                    edge_conds.append(f"target_symbol_id IN ({sph})")
                    edge_params.extend(old_sym_ids)
                affected_rows = conn.execute(
                    f"""
                    SELECT source_symbol_id, edge_type, target_name, line_no, col_no,
                           target_symbol_id, resolution_status
                    FROM code_edges
                    WHERE edge_type IN ('calls', 'imports', 'extends', 'implements', 'reads_table', 'writes_table')
                      AND ({' OR '.join(edge_conds)})
                    """,
                    edge_params,
                ).fetchall()
                for src_id, etype, tname, lno, cno, cur_tid, cur_status in affected_rows:
                    new_tid, new_status = _resolve_edge_target(tname, etype, by_qname, by_name)
                    if new_tid != cur_tid or new_status != cur_status:
                        conn.execute(
                            """
                            UPDATE code_edges
                            SET target_symbol_id = ?, resolution_status = ?
                            WHERE source_symbol_id = ? AND edge_type = ? AND target_name = ? AND line_no = ? AND col_no = ?
                            """,
                            (new_tid, new_status, src_id, etype, tname, lno, cno),
                        )
                        recomputed_edges += 1

            # Doc tags are finalized only after symbol_tags are settled for this run.
            for ddir in doc_dirs:
                did = ddir.name
                ast_tags = ast_tags_by_doc.get(did)
                if ast_tags is None and (doc_metas.get(did) or {}).get("category") == "code":
                    ast_tags = _symbol_tags_for_doc(conn, did)
                _upsert_doc_in_tx(conn, ddir, taxonomy=taxonomy, ast_tags=ast_tags)
                indexed_docs_count += 1

            current_fingerprints = {
                row[0]: (row[1], row[2])
                for row in conn.execute("SELECT doc_id, base_fingerprint, status FROM docs_meta")
            }
            changed_doc_ids = {
                did
                for did in disk_doc_ids
                if current_fingerprints.get(did) != existing_fingerprints.get(did)
            }
            changed_doc_ids |= set(deleted_doc_ids)
            if doc_id:
                changed_doc_ids.add(doc_id)
            _refresh_reference_dependents(conn, root, changed_doc_ids)

        refresh_markdown_relations_in_tx(conn)
        review_warning = project_graph_in_tx(conn, root)
        now = utc_now_iso()
        conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES ('generation_id', ?)", (str(new_gen),))
        conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES ('rebuild_state', 'ready')")
        conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES ('schema_version', '1.1')")
        conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES ('updated_at', ?)", (now,))

        conn.commit()
        _export_catalog(conn, root, new_gen)

        sym_count = conn.execute("SELECT COUNT(*) FROM code_symbols").fetchone()[0]
        edge_count = conn.execute("SELECT COUNT(*) FROM code_edges").fetchone()[0]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if materialize_drafts:
        from kb_cli.core.search.codegraph import materialize_draft_relations

        if materialize_draft_relations(root, doc_id=doc_id):
            latest_gen = get_generation_id(root)
            if latest_gen is not None:
                new_gen = latest_gen

    return {
        "generation_id": new_gen,
        "indexed_docs": indexed_docs_count,
        "code_symbols": sym_count,
        "code_edges": edge_count,
        "recomputed_edges": recomputed_edges,
        "rebuild_state": "ready",
        "warnings": [review_warning] if review_warning else [],
    }
