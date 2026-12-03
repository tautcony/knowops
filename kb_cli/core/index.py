"""Transactional SQLite index (7 tables), catalog.json export, and repo-scoped CodeGraph rebuild."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_index_schema_sql
from kb_cli.core.doc_utils import find_doc_dir, staging_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.parsers.code_java import parse_java
from kb_cli.parsers.code_pkg_prc import parse_pkg_prc
from kb_cli.parsers.code_shell import parse_shell
from kb_cli.parsers.code_sql import parse_sql


def index_db_path(root: Path) -> Path:
    return root / "kb" / "index" / "index.sqlite"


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


def _ensure_schema(conn: sqlite3.Connection, root: Path) -> None:
    ddl = load_index_schema_sql(root)
    conn.executescript(ddl)


def _upsert_doc_in_tx(conn: sqlite3.Connection, ddir: Path) -> None:
    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    did = meta["doc_id"]
    rel_doc_path = ddir.relative_to(ddir.parents[4]).as_posix()  # kb/docs/<cat>/<scn>/<doc_id>

    tags = list(meta.get("tags") or [])
    curated = meta.get("curated") or {}
    extra_tags = list(curated.get("extra_tags") or [])
    merged_tags = list(dict.fromkeys(tags + extra_tags))
    entities = list(meta.get("entities") or [])
    gov = meta.get("governance") or {}
    src = meta.get("source") or {}

    conn.execute(
        """
        INSERT INTO docs_meta (
            doc_id, path, title, category, scenario, summary, tag_type,
            tags_json, entities_json, owner, status, revision, update_state,
            source_id, source_type, source_key, content_hash, curated_notes, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            src.get("ingested_at") or utc_now_iso(),
        ),
    )

    conn.execute("DELETE FROM doc_tags WHERE doc_id = ?", (did,))
    seen_tags_lower: set[str] = set()
    for t in tags:
        tl = t.lower()
        if tl not in seen_tags_lower:
            seen_tags_lower.add(tl)
            conn.execute(
                "INSERT INTO doc_tags (doc_id, tag, tag_lower, is_curated) VALUES (?, ?, ?, 0)",
                (did, t, tl),
            )
    for t in extra_tags:
        tl = t.lower()
        if tl not in seen_tags_lower:
            seen_tags_lower.add(tl)
            conn.execute(
                "INSERT INTO doc_tags (doc_id, tag, tag_lower, is_curated) VALUES (?, ?, ?, 1)",
                (did, t, tl),
            )

    conn.execute("DELETE FROM doc_entities WHERE doc_id = ?", (did,))
    for ent in entities:
        conn.execute(
            "INSERT OR IGNORE INTO doc_entities (doc_id, entity, entity_lower, entity_kind) VALUES (?, ?, ?, ?)",
            (did, ent, ent.lower(), _classify_entity_kind(ent)),
        )

    conn.execute("DELETE FROM doc_relations WHERE source_doc_id = ?", (did,))
    for rel in meta.get("relations") or []:
        conn.execute(
            "INSERT OR IGNORE INTO doc_relations (source_doc_id, relation_type, target_doc_id, note) VALUES (?, ?, ?, ?)",
            (did, rel["type"], rel["target_doc_id"], rel.get("note")),
        )


def _extract_code_from_doc_or_staging(root: Path, ddir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Load CodeGraph symbols/edges from staging or by re-parsing raw source / doc.md."""
    did = ddir.name
    sfile = staging_dir(root, did) / "ingested.json"
    if sfile.is_file():
        payload = json.loads(sfile.read_text(encoding="utf-8"))
        pr = payload.get("parse_result") or {}
        return pr.get("symbols") or [], pr.get("edges") or [], payload["source_id"]

    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    src = meta.get("source") or {}
    repo_id = src.get("source_id", "unknown")
    if meta.get("category") != "code":
        return [], [], repo_id

    git_info = src.get("git") or {}
    commit_sha = git_info.get("commit_sha") or "local"
    file_path = git_info.get("file_path") or Path(src.get("raw_path", did)).name
    raw_path = Path(src.get("raw_path", ""))
    if raw_path.is_file():
        code_text = raw_path.read_text(encoding="utf-8", errors="replace")
    else:
        # Fallback: extract fenced code block from doc.md
        md_text = (ddir / "doc.md").read_text(encoding="utf-8")
        m = re.search(r"```[a-zA-Z0-9_-]*\n([\s\S]*?)\n```", md_text)
        code_text = m.group(1) if m else md_text

    scenario = meta.get("scenario")
    if scenario == "java":
        pr = parse_java(code_text, doc_id=did, repo_id=repo_id, commit_sha=commit_sha, file_path=file_path)
    elif scenario == "sql":
        pr = parse_sql(code_text, doc_id=did, repo_id=repo_id, commit_sha=commit_sha, file_path=file_path)
    elif scenario == "shell":
        pr = parse_shell(code_text, doc_id=did, repo_id=repo_id, commit_sha=commit_sha, file_path=file_path)
    elif scenario == "db_pkg_prc":
        pr = parse_pkg_prc(code_text, doc_id=did, repo_id=repo_id, commit_sha=commit_sha, file_path=file_path)
    else:
        return [], [], repo_id

    from dataclasses import asdict

    return [asdict(s) for s in pr.symbols], [asdict(e) for e in pr.edges], repo_id


def _rebuild_repo_codegraph_in_tx(
    conn: sqlite3.Connection,
    repo_id: str,
    symbols: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> None:
    """Atomically replace all CodeGraph symbols and edges for repo_id and resolve intra-repo edges."""
    conn.execute("DELETE FROM code_edges WHERE source_symbol_id LIKE ?", (f"{repo_id}::%",))
    conn.execute("DELETE FROM code_symbols WHERE repo_id = ?", (repo_id,))

    # Build lookup tables for static resolution
    by_qname: dict[str, str] = {}
    by_name: dict[str, list[str]] = {}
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
        by_qname[sym["qualified_name"]] = sym["symbol_id"]
        by_qname[sym["qualified_name"].upper()] = sym["symbol_id"]
        by_name.setdefault(sym["name"], []).append(sym["symbol_id"])
        by_name.setdefault(sym["name"].upper(), []).append(sym["symbol_id"])

    for edge in edges:
        target_sym_id = edge.get("target_symbol_id")
        res_status = edge.get("resolution_status", "unresolved")
        tname = edge["target_name"]

        if edge["edge_type"] in ("calls", "extends", "implements", "reads_table", "writes_table") and not target_sym_id:
            if tname in by_qname:
                target_sym_id = by_qname[tname]
                res_status = "resolved"
            elif tname.upper() in by_qname:
                target_sym_id = by_qname[tname.upper()]
                res_status = "resolved"
            else:
                short_name = tname.split(".")[-1]
                candidates = by_name.get(short_name) or by_name.get(short_name.upper()) or []
                if len(candidates) >= 1:
                    target_sym_id = candidates[0]
                    res_status = "resolved"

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


def run_index(
    root: Path,
    *,
    doc_id: str | None = None,
    rebuild: bool = False,
) -> dict[str, Any]:
    """Refresh or rebuild kb/index/index.sqlite and export matching catalog.json."""
    db_path = index_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    docs_root = root / "kb" / "docs"

    if doc_id:
        ddir = find_doc_dir(root, doc_id)
        if not ddir:
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)
        doc_dirs = [ddir]
    else:
        doc_dirs = sorted(p.parent for p in docs_root.glob("*/*/*/doc.meta.json")) if docs_root.is_dir() else []

    conn = sqlite3.connect(str(db_path))
    try:
        _ensure_schema(conn, root)
        conn.execute("BEGIN IMMEDIATE")

        cur = conn.execute("SELECT value FROM index_meta WHERE key = 'generation_id'")
        row = cur.fetchone()
        new_gen = (int(row[0]) + 1) if row else 1

        if rebuild:
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES ('rebuild_state', 'in_progress')"
            )
            conn.execute("DELETE FROM doc_relations")
            conn.execute("DELETE FROM doc_entities")
            conn.execute("DELETE FROM doc_tags")
            conn.execute("DELETE FROM docs_meta")
            conn.execute("DELETE FROM code_edges")
            conn.execute("DELETE FROM code_symbols")

        repo_symbols: dict[str, list[dict[str, Any]]] = {}
        repo_edges: dict[str, list[dict[str, Any]]] = {}
        affected_repos: set[str] = set()

        for ddir in doc_dirs:
            _upsert_doc_in_tx(conn, ddir)
            meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
            if meta.get("category") == "code":
                syms, edgs, rid = _extract_code_from_doc_or_staging(root, ddir)
                affected_repos.add(rid)
                repo_symbols.setdefault(rid, []).extend(syms)
                repo_edges.setdefault(rid, []).extend(edgs)

        # If updating a single doc_id in a repo, gather all code docs for that repo_id so resolution is complete
        if doc_id and affected_repos and not rebuild:
            for rid in list(affected_repos):
                repo_symbols[rid] = []
                repo_edges[rid] = []
                all_code_dirs = sorted(docs_root.glob("code/*/*/doc.meta.json")) if docs_root.is_dir() else []
                for mp in all_code_dirs:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                    if (m.get("source") or {}).get("source_id") == rid and (m.get("governance") or {}).get("status") != "deprecated":
                        syms, edgs, _ = _extract_code_from_doc_or_staging(root, mp.parent)
                        repo_symbols[rid].extend(syms)
                        repo_edges[rid].extend(edgs)

        for rid in affected_repos:
            _rebuild_repo_codegraph_in_tx(conn, rid, repo_symbols.get(rid, []), repo_edges.get(rid, []))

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

    return {
        "generation_id": new_gen,
        "indexed_docs": len(doc_dirs),
        "code_symbols": sym_count,
        "code_edges": edge_count,
        "rebuild_state": "ready",
    }
