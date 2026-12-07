"""Read-only query engine: browse, scoped ripgrep search, revision-checked fetch, and expand."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, read_source_code_for_meta
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.redact import redact_text
from kb_cli.core.db import index_db_file, open_index_db
from kb_cli.core.pipeline.meta import extract_sections
from kb_cli.core.tags import dedupe, expand_preset, normalize_tags
from kb_cli.core.search.knowledge_graph import (
    canonicalize_origins,
    origin_filter_values,
    query_edges,
    require_graph_projection_ready,
)


def resolve_tag_params(
    root: Path,
    *,
    tags: list[str] | str | None = None,
    exclude_tags: list[str] | str | None = None,
    preset: str | None = None,
    tag_mode: str | None = None,
) -> dict[str, Any]:
    """Normalize tag inputs, expand preset tags, and resolve the effective tag mode."""
    taxonomy = load_taxonomy(root)
    config = load_config(root)

    def _as_list(value: list[str] | str | None) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [p.strip() for p in value.split(",") if p.strip()]
        return [str(v).strip() for v in value if str(v).strip()]

    required = normalize_tags(_as_list(tags), taxonomy)
    excluded = normalize_tags(_as_list(exclude_tags), taxonomy)
    if preset:
        try:
            expanded = expand_preset(preset, taxonomy, config)
        except ValueError as exc:
            raise KBError(code="UNKNOWN_TAG_PRESET", message=str(exc), exit_code=EXIT_ERROR)
        required = dedupe(expanded["tags"] + required)
        excluded = dedupe(expanded["exclude_tags"] + excluded)

    mode = (tag_mode or ((config.get("search") or {}).get("default_tag_mode")) or "all").strip().lower()
    if mode not in ("all", "any"):
        raise KBError(
            code="INVALID_TAG_MODE",
            message=f"Invalid tag mode '{tag_mode}'. Expected 'all' or 'any'.",
            exit_code=EXIT_ERROR,
        )
    return {"tags": required, "exclude_tags": excluded, "tag_mode": mode}


def _open_readonly_db(root: Path) -> tuple[sqlite3.Connection, int | None]:
    return open_index_db(root, check_rebuild_state=True, read_only=True)


def query_docs_meta(
    conn: sqlite3.Connection,
    *,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    tags: list[str] | None = None,
    tag_mode: str = "all",
    exclude_tags: list[str] | None = None,
    owner: str | None = None,
    status: str | None = None,
    update_state: str | None = None,
    llm_processing_state: str | None = None,
    source_id: str | None = None,
    entity: str | None = None,
    related_to: str | None = None,
    relation_types: list[str] | None = None,
    relation_origins: list[str] | None = None,
    relation_direction: str = "both",
    include_deprecated: bool = False,
    query_text: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    where: list[str] = []
    joins: list[str] = []
    params: list[Any] = []
    having: str | None = None
    having_params: list[Any] = []

    if tags:
        joins.append("JOIN doc_tags dt ON d.doc_id = dt.doc_id")
        placeholders = ",".join("?" for _ in tags)
        where.append(f"dt.tag_lower IN ({placeholders})")
        params.extend(t.lower() for t in tags)
        if tag_mode == "any":
            having = "COUNT(DISTINCT dt.tag_lower) >= 1"
        else:
            having = "COUNT(DISTINCT dt.tag_lower) = ?"
            having_params.append(len(tags))

    if exclude_tags:
        placeholders = ",".join("?" for _ in exclude_tags)
        where.append(f"d.doc_id NOT IN (SELECT doc_id FROM doc_tags WHERE tag_lower IN ({placeholders}))")
        params.extend(t.lower() for t in exclude_tags)

    if entity:
        joins.append("JOIN doc_entities de ON d.doc_id = de.doc_id")
        where.append("de.entity_lower LIKE ?")
        params.append(f"%{entity.lower()}%")

    if relation_direction not in {"in", "out", "both"}:
        raise KBError(code="INVALID_RELATION_DIRECTION", message="Relation direction must be in, out, or both.")
    if related_to or relation_types or relation_origins:
        require_graph_projection_ready(conn)
        non_dep_peer = (
            ""
            if include_deprecated
            else (
                " AND NOT EXISTS (SELECT 1 FROM docs_meta peer "
                "WHERE peer.status = 'deprecated' "
                "AND (e.source_node_id = ('doc:' || peer.doc_id) OR e.target_node_id = ('doc:' || peer.doc_id)))"
            )
        )
        if relation_types or relation_origins:
            clauses: list[str] = []
            rel_params: list[Any] = []
            if related_to:
                if relation_direction in ("in", "both"):
                    clauses.append("e.source_node_id = ('doc:' || d.doc_id) AND e.target_node_id = ?")
                    rel_params.append("doc:" + related_to)
                if relation_direction in ("out", "both"):
                    clauses.append("e.target_node_id = ('doc:' || d.doc_id) AND e.source_node_id = ?")
                    rel_params.append("doc:" + related_to)
            else:
                if relation_direction in ("out", "both"):
                    clauses.append("e.source_node_id = ('doc:' || d.doc_id)")
                if relation_direction in ("in", "both"):
                    clauses.append("e.target_node_id = ('doc:' || d.doc_id)")
            extra = ""
            if relation_types:
                extra += " AND e.predicate IN (" + ",".join("?" for _ in relation_types) + ")"
                rel_params.extend(relation_types)
            if relation_origins:
                filter_origins = origin_filter_values(relation_origins) or relation_origins
                extra += " AND EXISTS (SELECT 1 FROM graph_evidence ge WHERE ge.edge_id=e.edge_id AND ge.origin IN (" + ",".join("?" for _ in filter_origins) + "))"
                rel_params.extend(filter_origins)
            where.append(
                "EXISTS (SELECT 1 FROM graph_edges e WHERE e.effective_state='active'"
                + non_dep_peer
                + " AND ("
                + " OR ".join(clauses or ["0"])
                + ")"
                + extra
                + ")"
            )
            params.extend(rel_params)
        elif related_to:
            rel_node = f"doc:{related_to}"
            if relation_direction == "out":
                where.append(
                    "d.doc_id IN (SELECT substr(e.target_node_id, 5) FROM graph_edges e "
                    "WHERE e.effective_state = 'active' AND e.source_node_id = ? AND e.target_node_id LIKE 'doc:%'"
                    + non_dep_peer
                    + ")"
                )
                params.append(rel_node)
            elif relation_direction == "in":
                where.append(
                    "d.doc_id IN (SELECT substr(e.source_node_id, 5) FROM graph_edges e "
                    "WHERE e.effective_state = 'active' AND e.target_node_id = ? AND e.source_node_id LIKE 'doc:%'"
                    + non_dep_peer
                    + ")"
                )
                params.append(rel_node)
            else:
                where.append(
                    "(d.doc_id IN (SELECT substr(e.target_node_id, 5) FROM graph_edges e "
                    "WHERE e.effective_state = 'active' AND e.source_node_id = ? AND e.target_node_id LIKE 'doc:%'"
                    + non_dep_peer
                    + ") OR d.doc_id IN (SELECT substr(e.source_node_id, 5) FROM graph_edges e "
                    "WHERE e.effective_state = 'active' AND e.target_node_id = ? AND e.source_node_id LIKE 'doc:%'"
                    + non_dep_peer
                    + "))"
                )
                params.extend([rel_node, rel_node])

    if categories:
        placeholders = ",".join("?" for _ in categories)
        where.append(f"d.category IN ({placeholders})")
        params.extend(categories)

    if scenarios:
        placeholders = ",".join("?" for _ in scenarios)
        where.append(f"d.scenario IN ({placeholders})")
        params.extend(scenarios)

    if owner:
        where.append("d.owner = ?")
        params.append(owner)

    if status:
        where.append("d.status = ?")
        params.append(status)
    elif not include_deprecated:
        where.append("d.status != 'deprecated'")

    if update_state:
        where.append("d.update_state = ?")
        params.append(update_state)
    if llm_processing_state:
        where.append("d.llm_processing_state = ?")
        params.append(llm_processing_state)
    if source_id:
        where.append("d.source_id = ?")
        params.append(source_id)
    if query_text:
        like = f"%{query_text.lower()}%"
        where.append("(LOWER(d.title) LIKE ? OR LOWER(d.doc_id) LIKE ? OR LOWER(d.summary) LIKE ?)")
        params.extend([like, like, like])

    full_sql = "SELECT d.* FROM docs_meta d"
    if joins:
        full_sql += " " + " ".join(joins)
    if where:
        full_sql += " WHERE " + " AND ".join(where)
    if having:
        full_sql += f" GROUP BY d.doc_id HAVING {having}"
        params.extend(having_params)
    full_sql += " ORDER BY d.category, d.scenario, d.doc_id"
    if limit is not None:
        full_sql += " LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
    return conn.execute(full_sql, params).fetchall()


_filter_candidates = query_docs_meta


def _matching_symbols(
    conn: sqlite3.Connection,
    *,
    tags: list[str] | None,
    tag_mode: str = "all",
    exclude_tags: list[str] | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Return code symbols whose symbol_tags satisfy the requested tag filter."""
    if not tags:
        return []
    required = {t.lower() for t in tags}
    excluded = {t.lower() for t in (exclude_tags or [])}
    rows = conn.execute(
        """
        SELECT st.symbol_id, st.tag, s.doc_id, s.repo_id, s.file_path, s.lang, s.kind,
               s.qualified_name, s.name, s.start_line, s.end_line
        FROM symbol_tags st
        JOIN code_symbols s ON s.symbol_id = st.symbol_id
        """
    ).fetchall()
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = grouped.setdefault(
            row["symbol_id"],
            {
                "symbol_id": row["symbol_id"],
                "doc_id": row["doc_id"],
                "repo_id": row["repo_id"],
                "file_path": row["file_path"],
                "lang": row["lang"],
                "kind": row["kind"],
                "name": row["name"],
                "qualified_name": row["qualified_name"],
                "start_line": row["start_line"],
                "end_line": row["end_line"],
                "tags": [],
            },
        )
        entry["tags"].append(row["tag"])

    out: list[dict[str, Any]] = []
    for entry in grouped.values():
        lowered = {t.lower() for t in entry["tags"]}
        if excluded & lowered:
            continue
        if tag_mode == "any":
            if not (required & lowered):
                continue
        elif not required <= lowered:
            continue
        entry["tags"] = sorted(entry["tags"])
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def browse_docs(
    root: Path,
    *,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    tags: list[str] | None = None,
    tag_mode: str | None = None,
    exclude_tags: list[str] | None = None,
    preset: str | None = None,
    include_symbols: bool = False,
    owner: str | None = None,
    status: str | None = None,
) -> tuple[dict[str, Any], int | None]:
    tag_params = resolve_tag_params(
        root, tags=tags, exclude_tags=exclude_tags, preset=preset, tag_mode=tag_mode
    )
    conn, gen_id = _open_readonly_db(root)
    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tags=tag_params["tags"],
            tag_mode=tag_params["tag_mode"],
            exclude_tags=tag_params["exclude_tags"],
            owner=owner,
            status=status,
        )
        docs = [
            {
                "doc_id": r["doc_id"],
                "title": r["title"],
                "source_path": r["source_key"],
                "category": r["category"],
                "scenario": r["scenario"],
                "summary": r["summary"],
                "tags": json.loads(r["tags_json"] or "[]"),
                "status": r["status"],
                "update_state": r["update_state"],
                "revision": r["revision"],
                "owner": r["owner"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
        data: dict[str, Any] = {
            "total": len(docs),
            "tag_mode": tag_params["tag_mode"],
            "applied_tags": tag_params["tags"],
            "excluded_tags": tag_params["exclude_tags"],
            "docs": docs,
        }
        if preset:
            data["preset"] = preset
        if include_symbols:
            data["symbols"] = _matching_symbols(
                conn,
                tags=tag_params["tags"],
                tag_mode=tag_params["tag_mode"],
                exclude_tags=tag_params["exclude_tags"],
            )
        return data, gen_id
    finally:
        conn.close()


def _run_rg_on_files(pattern: str, files: list[Path], *, is_regex: bool) -> dict[str, list[tuple[int, str]]]:
    """Run rg --json on candidate files and return {abs_path: [(line_no, line_text)]}."""
    rg_bin = shutil.which("rg")
    if rg_bin is None:
        raise KBError(code="RG_NOT_FOUND", message="ripgrep (rg) binary not found in PATH.", exit_code=EXIT_ERROR)

    if not files:
        return {}

    cmd = [rg_bin, "--json", "--line-number", "--no-heading"]
    if not is_regex:
        cmd.append("--fixed-strings")
    cmd.extend(["-e", pattern, "--"])
    cmd.extend(str(f) for f in files)

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode not in (0, 1):
        raise KBError(
            code="RG_EXECUTION_ERROR",
            message=f"rg failed: {proc.stderr.strip()}",
            exit_code=EXIT_ERROR,
        )

    matches: dict[str, list[tuple[int, str]]] = {}
    for raw_line in proc.stdout.splitlines():
        if not raw_line.strip():
            continue
        evt = json.loads(raw_line)
        if evt.get("type") == "match":
            data = evt["data"]
            fpath = str(Path(data["path"]["text"]).resolve())
            lno = int(data["line_number"])
            ltext = data["lines"]["text"].rstrip("\r\n")
            matches.setdefault(fpath, []).append((lno, ltext))
    return matches


def _find_section_for_line(sections: list[dict[str, Any]], line_no: int) -> dict[str, Any]:
    for sec in sections:
        if sec["start_line"] <= line_no <= sec["end_line"]:
            return sec
    if sections:
        return sections[0]
    return {"heading": "Document", "anchor": "#document", "start_line": 1, "end_line": max(1, line_no)}


def search_docs(
    root: Path,
    *,
    query: str,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    tags: list[str] | None = None,
    tag_mode: str | None = None,
    exclude_tags: list[str] | None = None,
    preset: str | None = None,
    include_symbols: bool = False,
    entity: str | None = None,
    related_to: str | None = None,
    relation_types: list[str] | None = None,
    relation_origins: list[str] | None = None,
    relation_direction: str = "both",
    owner: str | None = None,
    status: str | None = None,
    top_k: int = 10,
    regex: bool = False,
) -> tuple[dict[str, Any], int | None]:
    if regex:
        try:
            re.compile(query)
        except re.error as exc:
            raise KBError(code="INVALID_REGEX", message=f"Invalid regex '{query}': {exc}", exit_code=EXIT_ERROR)
    relation_origins = canonicalize_origins(relation_origins) if relation_origins else None

    tag_params = resolve_tag_params(
        root, tags=tags, exclude_tags=exclude_tags, preset=preset, tag_mode=tag_mode
    )
    conn, gen_id = _open_readonly_db(root)
    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tags=tag_params["tags"],
            tag_mode=tag_params["tag_mode"],
            exclude_tags=tag_params["exclude_tags"],
            entity=entity,
            related_to=related_to,
            relation_types=relation_types,
            relation_origins=relation_origins,
            relation_direction=relation_direction,
            owner=owner,
            status=status,
        )
        if related_to and not relation_types and not relation_origins:
            rel_node = f"doc:{related_to}"
            relation_where = (
                "source_node_id = ? AND target_node_id LIKE 'doc:%'"
                if relation_direction == "out"
                else "target_node_id = ? AND source_node_id LIKE 'doc:%'"
                if relation_direction == "in"
                else "((source_node_id = ? AND target_node_id LIKE 'doc:%') OR (target_node_id = ? AND source_node_id LIKE 'doc:%'))"
            )
            relation_params = [rel_node] if relation_direction != "both" else [rel_node, rel_node]
            related_rows = conn.execute(
                f"""
                SELECT substr(source_node_id, 5) AS source_doc_id,
                       substr(target_node_id, 5) AS target_doc_id,
                       predicate AS relation_type,
                       edge_id,
                       effective_state
                FROM graph_edges
                WHERE effective_state = 'active' AND {relation_where}
                """,
                relation_params,
            ).fetchall()
            related_doc_ids: set[str] = set()
            for relation in related_rows:
                if relation_direction == "out" or (relation_direction == "both" and relation["source_doc_id"] == related_to):
                    related_doc_ids.add(str(relation["target_doc_id"]))
                else:
                    related_doc_ids.add(str(relation["source_doc_id"]))
            rows = [row for row in rows if str(row["doc_id"]) in related_doc_ids]
        symbols = (
            _matching_symbols(
                conn,
                tags=tag_params["tags"],
                tag_mode=tag_params["tag_mode"],
                exclude_tags=tag_params["exclude_tags"],
            )
            if include_symbols
            else []
        )
    finally:
        conn.close()

    file_map: dict[str, sqlite3.Row] = {}
    candidate_files: list[Path] = []
    for r in rows:
        ddir = (root / r["path"]).resolve()
        md_file = (ddir / "doc.md").resolve()
        if md_file.is_file():
            file_map[str(md_file)] = r
            candidate_files.append(md_file)
        ext_file = (ddir / "extraction.md").resolve()
        if ext_file.is_file() and r["llm_processing_state"] == "current":
            file_map[str(ext_file)] = r
            candidate_files.append(ext_file)

    code_rows = [r for r in rows if r["category"] == "code"]

    terms = [query] if regex else [t for t in query.split() if t]
    if not terms:
        terms = [query]

    # Intersect matching files across all terms
    per_file_hits: dict[str, list[tuple[int, str]]] = {}
    remaining_files = candidate_files
    for idx, term in enumerate(terms):
        term_matches = _run_rg_on_files(term, remaining_files, is_regex=regex)
        if idx == 0:
            per_file_hits = term_matches
        else:
            per_file_hits = {
                fp: per_file_hits[fp] + term_matches[fp]
                for fp in term_matches
                if fp in per_file_hits
            }
        remaining_files = [Path(fp) for fp in per_file_hits.keys()]
        if not remaining_files:
            break

    hits: list[dict[str, Any]] = []
    for fpath, matched in per_file_hits.items():
        row = file_map[fpath]
        fpath_obj = Path(fpath)
        hit_file = fpath_obj.name
        meta_path = fpath_obj.parent / "doc.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
        if hit_file == "extraction.md":
            sections = extract_sections(fpath_obj.read_text(encoding="utf-8"))
        else:
            sections = meta.get("sections") or []
        tags_list = json.loads(row["tags_json"])

        matched_lines = sorted({lno for lno, _ in matched})
        first_line = matched_lines[0] if matched_lines else 1
        sec = _find_section_for_line(sections, first_line)
        snippet = "\n".join(text for _, text in matched[:5])

        title_bonus = 5.0 if query.lower() in row["title"].lower() else 0.0
        tag_bonus = 2.0 if any(query.lower() in t.lower() for t in tags_list) else 0.0
        score = round(len(matched_lines) + title_bonus + tag_bonus, 2)

        hits.append(
            {
                "doc_id": row["doc_id"],
                "title": row["title"],
                "source_path": row["source_key"],
                "category": row["category"],
                "scenario": row["scenario"],
                "tags": tags_list,
                "revision": row["revision"],
                "content_hash": row["content_hash"],
                "status": row["status"],
                "update_state": row["update_state"],
                "match_type": "regex" if regex else "rg",
                "file": hit_file,
                "heading": sec["heading"],
                "anchor": sec["anchor"],
                "start_line": sec["start_line"],
                "end_line": sec["end_line"],
                "matched_lines": matched_lines,
                "snippet": snippet,
                "score": score,
            }
        )

    hit_doc_ids = {h["doc_id"] for h in hits}
    for r in code_rows:
        if r["doc_id"] in hit_doc_ids:
            continue
        ddir = root / r["path"]
        meta_path = ddir / "doc.meta.json"
        if not meta_path.is_file():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        raw_text, origin = read_source_code_for_meta(root, meta, allow_archive=False)
        if not raw_text:
            continue
        redacted_raw, _ = redact_text(raw_text)
        raw_lines = redacted_raw.splitlines()
        matched_raw: list[tuple[int, str]] = []
        all_terms_ok = True
        for term in terms:
            if regex:
                pat = re.compile(term)
                term_hits = [(idx, ln) for idx, ln in enumerate(raw_lines, start=1) if pat.search(ln)]
            else:
                term_hits = [(idx, ln) for idx, ln in enumerate(raw_lines, start=1) if term in ln]
            if not term_hits:
                all_terms_ok = False
                break
            matched_raw.extend(term_hits)
        if not all_terms_ok or not matched_raw:
            continue
        matched_lines = sorted({lno for lno, _ in matched_raw})
        tags_list = json.loads(r["tags_json"])
        snippet = "\n".join(text for _, text in matched_raw[:5])
        title_bonus = 5.0 if query.lower() in r["title"].lower() else 0.0
        tag_bonus = 2.0 if any(query.lower() in t.lower() for t in tags_list) else 0.0
        score = round(len(matched_lines) + title_bonus + tag_bonus, 2)
        hits.append(
            {
                "doc_id": r["doc_id"],
                "title": r["title"],
                "source_path": r["source_key"],
                "category": r["category"],
                "scenario": r["scenario"],
                "tags": tags_list,
                "revision": r["revision"],
                "content_hash": r["content_hash"],
                "status": r["status"],
                "update_state": r["update_state"],
                "match_type": "git_source" if origin.startswith("git:") else "raw_source",
                "file": origin or "raw",
                "heading": r["title"],
                "anchor": "#source",
                "start_line": matched_lines[0],
                "end_line": matched_lines[-1],
                "matched_lines": matched_lines,
                "snippet": snippet,
                "score": score,
            }
        )

    hits.sort(key=lambda h: (-h["score"], h["doc_id"]))
    hits = hits[:top_k]

    data: dict[str, Any] = {
        "query": query,
        "mode": "regex" if regex else "scoped_rg",
        "candidate_docs": len(candidate_files),
        "tag_mode": tag_params["tag_mode"],
        "applied_tags": tag_params["tags"],
        "excluded_tags": tag_params["exclude_tags"],
        "hits": hits,
    }
    if related_to or relation_types or relation_origins:
        graph_conn, _ = _open_readonly_db(root)
        try:
            for hit in hits:
                evidence_direction = ("out" if relation_direction == "in" else "in" if relation_direction == "out" else "both") if related_to else relation_direction
                result = query_edges(graph_conn, node_id=f"doc:{hit['doc_id']}", direction=evidence_direction, predicates=relation_types, origins=relation_origins)
                edge_list = result["edges"]
                if related_to:
                    wanted_node = f"doc:{related_to}"
                    edge_list = [edge for edge in edge_list if wanted_node in (edge["source_node_id"], edge["target_node_id"])]
                hit["relationship_paths"] = [
                    {"node_ids": [edge["source_node_id"], edge["target_node_id"]], "edges": [edge]}
                    for edge in edge_list
                ]
        finally:
            graph_conn.close()
    if preset:
        data["preset"] = preset
    if include_symbols:
        data["symbols"] = symbols
    return data, gen_id


def fetch_doc(
    root: Path,
    *,
    doc_id: str,
    file: str = "doc.md",
    section: str | None = None,
    lines: str | None = None,
    revision: int | None = None,
    with_meta: bool = False,
) -> tuple[dict[str, Any], int | None]:
    if file not in ("doc.md", "extraction.md", "raw"):
        raise KBError(
            code="INVALID_FILE",
            message=f"Unsupported file '{file}'. Expected 'doc.md', 'extraction.md', or 'raw'.",
            exit_code=EXIT_ERROR,
        )
    ddir = find_doc_dir(root, doc_id)
    if not ddir:
        raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)

    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    gov = meta.get("governance") or {}

    current_rev = int(gov.get("revision", 1))
    if revision is not None and current_rev != revision:
        raise KBError(
            code="REVISION_MISMATCH",
            message=f"Expected revision {revision}, but current revision is {current_rev}.",
            exit_code=EXIT_ERROR,
            details={"doc_id": doc_id, "expected_revision": revision, "current_revision": current_rev},
        )

    origin_label = file
    if file == "raw":
        raw_text, origin_label = read_source_code_for_meta(root, meta, allow_archive=False)
        if raw_text is None:
            raise KBError(code="FILE_NOT_FOUND", message=f"Original source code not found for '{doc_id}'.", exit_code=EXIT_ERROR)
        target_text, _ = redact_text(raw_text)
    else:
        target_path = ddir / file
        if not target_path.is_file():
            raise KBError(code="FILE_NOT_FOUND", message=f"File '{file}' not found for '{doc_id}'.", exit_code=EXIT_ERROR)
        target_text = target_path.read_text(encoding="utf-8")
    md_lines = target_text.splitlines()
    total_lines = max(1, len(md_lines))
    start_line = 1
    end_line = total_lines
    matched_section: str | None = None

    if section:
        target_sec = None
        sections_list = extract_sections(target_text) if file == "extraction.md" else (meta.get("sections") or [])
        for sec in sections_list:
            if sec["anchor"] == section or sec["heading"] == section:
                target_sec = sec
                break
        if not target_sec:
            raise KBError(
                code="SECTION_NOT_FOUND",
                message=f"Section '{section}' not found in '{doc_id}'.",
                exit_code=EXIT_ERROR,
            )
        start_line = int(target_sec["start_line"])
        end_line = int(target_sec["end_line"])
        matched_section = target_sec["anchor"]
    elif lines:
        m = re.match(r"^(\d+)-(\d+)$", lines.strip())
        if not m:
            raise KBError(code="INVALID_LINES", message=f"Invalid --lines '{lines}', expected A-B.", exit_code=EXIT_ERROR)
        start_line = max(1, int(m.group(1)))
        end_line = min(total_lines, int(m.group(2)))
        if start_line > end_line:
            raise KBError(code="INVALID_LINES", message=f"Line range {start_line}-{end_line} is empty.", exit_code=EXIT_ERROR)

    content = "\n".join(md_lines[start_line - 1 : end_line])
    db_path = index_db_file(root)
    gen_id = None
    if db_path.is_file():
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        row = conn.execute("SELECT value FROM index_meta WHERE key = 'generation_id'").fetchone()
        gen_id = int(row[0]) if row else None
        conn.close()

    data: dict[str, Any] = {
        "doc_id": doc_id,
        "file": file,
        "origin": origin_label,
        "raw_path": (meta.get("source") or {}).get("raw_path"),
        "git": (meta.get("source") or {}).get("git"),
        "path": ddir.relative_to(root).as_posix(),
        "revision": current_rev,
        "content_hash": (meta.get("source") or {}).get("content_hash"),
        "status": gov.get("status"),
        "update_state": gov.get("update_state"),
        "section": matched_section,
        "start_line": start_line,
        "end_line": end_line,
        "content": content,
    }
    if with_meta:
        data["meta"] = meta
    return data, gen_id


def expand_doc(
    root: Path,
    *,
    doc_id: str,
    depth: int = 1,
    direction: str = "both",
    include_entity_candidates: bool = False,
    include_rejected: bool = False,
    include_deprecated: bool = False,
) -> tuple[dict[str, Any], int | None]:
    conn, gen_id = _open_readonly_db(root)
    try:
        require_graph_projection_ready(conn)
        root_row = conn.execute("SELECT * FROM docs_meta WHERE doc_id = ?", (doc_id,)).fetchone()
        if not root_row:
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found in index.", exit_code=EXIT_ERROR)

        explicit: list[dict[str, Any]] = []
        visited = {doc_id}
        frontier = [doc_id]
        nr_clause = ""
        dep_clause = "" if include_deprecated else "AND d.status != 'deprecated'"

        def append_relation(row: sqlite3.Row, *, edge_direction: str, source_id: str, target_id: str) -> bool:
            edge_id = str(row["edge_id"])
            edge_meta = json.loads(row["edge_json"])
            review_state = str(row["graph_review_state"])
            effective_state = str(row["graph_effective_state"])
            if effective_state == "rejected" and not include_rejected:
                return False
            origins = canonicalize_origins(edge_meta.get("origins") or [])
            peer_id = target_id if edge_direction == "out" else source_id
            item = {
                "direction": edge_direction,
                "relation_type": row["relation_type"],
                "relation_origin": origins[0] if origins else "metadata",
                "origins": origins,
                "target_doc_id": peer_id,
                "title": row["title"],
                "category": row["category"],
                "status": row["status"],
                "update_state": row["update_state"],
                "note": edge_meta.get("note"),
                "edge_id": edge_id,
                "review_state": review_state,
                "effective_state": effective_state,
            }
            if edge_meta.get("reason"):
                item["reason"] = edge_meta.get("reason")
            if edge_meta.get("actor"):
                item["actor"] = edge_meta.get("actor")
            explicit.append(item)
            if peer_id not in visited:
                visited.add(peer_id)
                next_frontier.append(peer_id)
            return True

        for _ in range(max(1, depth)):
            next_frontier: list[str] = []
            for cur_id in frontier:
                cur_node = f"doc:{cur_id}"
                if direction in ("both", "out"):
                    out_rows = conn.execute(
                        f"""
                        SELECT ge.predicate AS relation_type,
                               substr(ge.target_node_id, 5) AS target_doc_id,
                               ge.edge_id,
                               ge.edge_json,
                               ge.review_state AS graph_review_state,
                               ge.resolution_state AS graph_resolution_state,
                               ge.effective_state AS graph_effective_state,
                               d.title, d.category, d.status, d.update_state
                        FROM graph_edges ge
                        JOIN docs_meta d ON substr(ge.target_node_id, 5) = d.doc_id
                        WHERE ge.source_node_id = ?
                          AND ge.target_node_id LIKE 'doc:%'
                          {dep_clause} {nr_clause}
                        """,
                        (cur_node,),
                    ).fetchall()
                    for r in out_rows:
                        append_relation(r, edge_direction="out", source_id=cur_id, target_id=str(r["target_doc_id"]))

                if direction in ("both", "in"):
                    in_rows = conn.execute(
                        f"""
                        SELECT ge.predicate AS relation_type,
                               substr(ge.source_node_id, 5) AS target_doc_id,
                               ge.edge_id,
                               ge.edge_json,
                               ge.review_state AS graph_review_state,
                               ge.resolution_state AS graph_resolution_state,
                               ge.effective_state AS graph_effective_state,
                               d.title, d.category, d.status, d.update_state
                        FROM graph_edges ge
                        JOIN docs_meta d ON substr(ge.source_node_id, 5) = d.doc_id
                        WHERE ge.target_node_id = ?
                          AND ge.source_node_id LIKE 'doc:%'
                          {dep_clause} {nr_clause}
                        """,
                        (cur_node,),
                    ).fetchall()
                    for r in in_rows:
                        append_relation(r, edge_direction="in", source_id=str(r["target_doc_id"]), target_id=str(cur_id))
            frontier = next_frontier
            if not frontier:
                break

        candidates: list[dict[str, Any]] = []
        if include_entity_candidates:
            cand_rows = conn.execute(
                f"""
                SELECT DISTINCT e2.entity, e2.doc_id AS target_doc_id, d.title, d.category
                FROM doc_entities e1
                JOIN doc_entities e2 ON e1.entity_lower = e2.entity_lower AND e1.doc_id != e2.doc_id
                JOIN docs_meta d ON e2.doc_id = d.doc_id
                WHERE e1.doc_id = ? {nr_clause}
                LIMIT 50
                """,
                (doc_id,),
            ).fetchall()
            for r in cand_rows:
                candidates.append(
                    {
                        "entity": r["entity"],
                        "target_doc_id": r["target_doc_id"],
                        "title": r["title"],
                        "category": r["category"],
                    }
                )

        return {
            "doc_id": doc_id,
            "explicit_relations": explicit,
            "shared_entity_candidates": candidates,
        }, gen_id
    finally:
        conn.close()


def tag_facets(
    root: Path,
    *,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    status: str | None = None,
    preset: str | None = None,
    tags: list[str] | str | None = None,
    tag_mode: str | None = None,
) -> dict[str, Any]:
    """Aggregate document and symbol tag counts grouped by namespace."""
    from kb_cli.core.config import load_taxonomy
    from kb_cli.core.db import index_db_file
    from kb_cli.core.tags import _labels_by_tag, tag_value

    if not index_db_file(root).is_file():
        return {"index_ready": False, "namespaces": {}, "generation_id": None}

    taxonomy = load_taxonomy(root)
    tag_params = resolve_tag_params(root, tags=tags, preset=preset, tag_mode=tag_mode)
    try:
        conn, gen_id = _open_readonly_db(root)
    except KBError:
        return {"index_ready": False, "namespaces": {}, "generation_id": None}

    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tags=tag_params["tags"],
            tag_mode=tag_params["tag_mode"],
            exclude_tags=tag_params["exclude_tags"],
            status=status,
        )
        doc_ids = [r["doc_id"] for r in rows]

        doc_counts: dict[tuple[str, str], int] = {}
        if doc_ids:
            placeholders = ",".join("?" for _ in doc_ids)
            for namespace, tag, count in conn.execute(
                f"""
                SELECT namespace, tag, COUNT(*) FROM doc_tags
                WHERE doc_id IN ({placeholders})
                GROUP BY namespace, tag
                """,
                doc_ids,
            ).fetchall():
                doc_counts[(namespace, tag)] = int(count)

        symbol_counts: dict[tuple[str, str], int] = {}
        if doc_ids:
            placeholders = ",".join("?" for _ in doc_ids)
            for namespace, tag, count in conn.execute(
                f"""
                SELECT st.namespace, st.tag, COUNT(DISTINCT st.symbol_id)
                FROM symbol_tags st
                JOIN code_symbols s ON s.symbol_id = st.symbol_id
                WHERE s.doc_id IN ({placeholders})
                GROUP BY st.namespace, st.tag
                """,
                doc_ids,
            ).fetchall():
                symbol_counts[(namespace, tag)] = int(count)

        labels = _labels_by_tag(taxonomy)
        namespaces: dict[str, list[dict[str, Any]]] = {}
        for (namespace, tag), count in sorted(doc_counts.items()):
            namespaces.setdefault(namespace, []).append(
                {
                    "tag": tag,
                    "label": (labels.get(tag) or {}).get("label") or tag_value(tag),
                    "documents": count,
                    "symbols": symbol_counts.get((namespace, tag), 0),
                }
            )

        return {
            "index_ready": True,
            "generation_id": gen_id,
            "filtered_documents": len(doc_ids),
            "tag_mode": tag_params["tag_mode"],
            "applied_tags": tag_params["tags"],
            "namespaces": namespaces,
        }
    finally:
        conn.close()
