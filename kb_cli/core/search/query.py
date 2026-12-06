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
from kb_cli.core.extraction.state import compute_llm_processing_state
from kb_cli.core.redact import redact_text
from kb_cli.core.db import index_db_file, open_index_db
from kb_cli.core.pipeline.meta import extract_sections
from kb_cli.core.tags import dedupe, expand_preset, normalize_tags
from kb_cli.core.search.knowledge_graph import (
    graph_projection_is_pending,
    normalize_origins,
    origin_filter_values,
    query_edges,
    read_edge_reviews,
    require_graph_projection_ready,
    stable_edge_id,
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


def resolve_include_needs_review(root: Path, flag: bool | None) -> bool:
    if flag is not None:
        return flag
    cfg = load_config(root)
    return bool((cfg.get("search") or {}).get("include_needs_review", True))


def _open_readonly_db(root: Path) -> tuple[sqlite3.Connection, int | None]:
    return open_index_db(root, check_rebuild_state=True, read_only=True)


def _filter_candidates(
    conn: sqlite3.Connection,
    *,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    tag_type: str | None = None,
    tags: list[str] | None = None,
    tag_mode: str = "all",
    exclude_tags: list[str] | None = None,
    owner: str | None = None,
    status: str | None = None,
    entity: str | None = None,
    related_to: str | None = None,
    relation_types: list[str] | None = None,
    relation_origins: list[str] | None = None,
    relation_direction: str = "both",
    include_needs_review: bool = True,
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
        if relation_types or relation_origins:
            require_graph_projection_ready(conn)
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
            where.append("EXISTS (SELECT 1 FROM graph_edges e WHERE e.effective_state='active' AND (" + " OR ".join(clauses or ["0"]) + ")" + extra + ")")
            params.extend(rel_params)
        elif related_to:
            if relation_direction == "out":
                where.append("d.doc_id IN (SELECT target_doc_id FROM doc_relations WHERE source_doc_id = ?)")
                params.append(related_to)
            elif relation_direction == "in":
                where.append("d.doc_id IN (SELECT source_doc_id FROM doc_relations WHERE target_doc_id = ?)")
                params.append(related_to)
            else:
                where.append(
                    "(d.doc_id IN (SELECT target_doc_id FROM doc_relations WHERE source_doc_id = ?) "
                    "OR d.doc_id IN (SELECT source_doc_id FROM doc_relations WHERE target_doc_id = ?))"
                )
                params.extend([related_to, related_to])

    if categories:
        placeholders = ",".join("?" for _ in categories)
        where.append(f"d.category IN ({placeholders})")
        params.extend(categories)

    if scenarios:
        placeholders = ",".join("?" for _ in scenarios)
        where.append(f"d.scenario IN ({placeholders})")
        params.extend(scenarios)

    if tag_type:
        where.append("d.tag_type = ?")
        params.append(tag_type)

    if owner:
        where.append("d.owner = ?")
        params.append(owner)

    if status:
        where.append("d.status = ?")
        params.append(status)
    else:
        where.append("d.status != 'deprecated'")

    if not include_needs_review:
        where.append("d.update_state != 'needs_review'")

    full_sql = "SELECT d.* FROM docs_meta d"
    if joins:
        full_sql += " " + " ".join(joins)
    if where:
        full_sql += " WHERE " + " AND ".join(where)
    if having:
        full_sql += f" GROUP BY d.doc_id HAVING {having}"
        params.extend(having_params)
    full_sql += " ORDER BY d.category, d.scenario, d.doc_id"
    return conn.execute(full_sql, params).fetchall()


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
    tag_type: str | None = None,
    tags: list[str] | None = None,
    tag_mode: str | None = None,
    exclude_tags: list[str] | None = None,
    preset: str | None = None,
    include_symbols: bool = False,
    owner: str | None = None,
    status: str | None = None,
    include_needs_review: bool | None = None,
) -> tuple[dict[str, Any], int | None]:
    inc_nr = resolve_include_needs_review(root, include_needs_review)
    tag_params = resolve_tag_params(
        root, tags=tags, exclude_tags=exclude_tags, preset=preset, tag_mode=tag_mode
    )
    conn, gen_id = _open_readonly_db(root)
    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tag_type=tag_type,
            tags=tag_params["tags"],
            tag_mode=tag_params["tag_mode"],
            exclude_tags=tag_params["exclude_tags"],
            owner=owner,
            status=status,
            include_needs_review=inc_nr,
        )
        docs = [
            {
                "doc_id": r["doc_id"],
                "title": r["title"],
                "source_path": r["source_key"],
                "category": r["category"],
                "scenario": r["scenario"],
                "summary": r["summary"],
                "tag_type": r["tag_type"],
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
            "include_needs_review": inc_nr,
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
    tag_type: str | None = None,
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
    include_needs_review: bool | None = None,
    regex: bool = False,
) -> tuple[dict[str, Any], int | None]:
    if regex:
        try:
            re.compile(query)
        except re.error as exc:
            raise KBError(code="INVALID_REGEX", message=f"Invalid regex '{query}': {exc}", exit_code=EXIT_ERROR)
    relation_origins = normalize_origins(relation_origins)

    inc_nr = resolve_include_needs_review(root, include_needs_review)
    tag_params = resolve_tag_params(
        root, tags=tags, exclude_tags=exclude_tags, preset=preset, tag_mode=tag_mode
    )
    conn, gen_id = _open_readonly_db(root)
    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tag_type=tag_type,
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
            include_needs_review=inc_nr,
        )
        if related_to and not relation_types and not relation_origins:
            projection_pending = graph_projection_is_pending(conn)
            relation_where = "r.source_doc_id = ?" if relation_direction == "out" else "r.target_doc_id = ?" if relation_direction == "in" else "(r.source_doc_id = ? OR r.target_doc_id = ?)"
            relation_params = [related_to] if relation_direction != "both" else [related_to, related_to]
            related_rows = conn.execute(
                f"""
                SELECT r.source_doc_id, r.target_doc_id, r.relation_type,
                       ge.edge_id, ge.effective_state
                FROM doc_relations r
                LEFT JOIN graph_edges ge ON ge.source_node_id = ('doc:' || r.source_doc_id)
                  AND ge.target_node_id = ('doc:' || r.target_doc_id) AND ge.predicate = r.relation_type
                WHERE {relation_where}
                """,
                relation_params,
            ).fetchall()
            reviews = read_edge_reviews(root)[0] if projection_pending else {}
            related_doc_ids: set[str] = set()
            for relation in related_rows:
                edge_id = relation["edge_id"] or stable_edge_id(
                    str(relation["source_doc_id"]), str(relation["relation_type"]), str(relation["target_doc_id"])
                )
                decision = reviews.get(edge_id) if projection_pending else None
                effective_state = (decision or {}).get("review_state") or relation["effective_state"]
                if effective_state != "rejected":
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
        md_text: str | None = None
        if md_file.is_file():
            file_map[str(md_file)] = r
            candidate_files.append(md_file)
            md_text = md_file.read_text(encoding="utf-8")
        ext_file = (ddir / "extraction.md").resolve()
        if ext_file.is_file():
            meta_file = ddir / "doc.meta.json"
            meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
            ext_text = ext_file.read_text(encoding="utf-8")
            if compute_llm_processing_state(meta, md_text, extraction_md=ext_text, doc_dir=ddir) == "current":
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
        "include_needs_review": inc_nr,
        "tag_mode": tag_params["tag_mode"],
        "applied_tags": tag_params["tags"],
        "excluded_tags": tag_params["exclude_tags"],
        "hits": hits,
    }
    if related_to or relation_types or relation_origins:
        graph_conn, _ = _open_readonly_db(root)
        try:
            if graph_projection_is_pending(graph_conn) and not relation_types and not relation_origins:
                for hit in hits:
                    hit["relationship_paths"] = []
            else:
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
    include_needs_review: bool | None = None,
) -> tuple[dict[str, Any], int | None]:
    if file not in ("doc.md", "extraction.md", "raw"):
        raise KBError(
            code="INVALID_FILE",
            message=f"Unsupported file '{file}'. Expected 'doc.md', 'extraction.md', or 'raw'.",
            exit_code=EXIT_ERROR,
        )
    inc_nr = resolve_include_needs_review(root, include_needs_review)
    ddir = find_doc_dir(root, doc_id)
    if not ddir:
        raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)

    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    gov = meta.get("governance") or {}
    if not inc_nr and gov.get("update_state") == "needs_review":
        raise KBError(
            code="DOC_NOT_FOUND",
            message=f"Document '{doc_id}' is excluded because update_state is needs_review.",
            exit_code=EXIT_ERROR,
        )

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
    include_needs_review: bool | None = None,
) -> tuple[dict[str, Any], int | None]:
    inc_nr = resolve_include_needs_review(root, include_needs_review)
    conn, gen_id = _open_readonly_db(root)
    try:
        projection_pending = graph_projection_is_pending(conn)
        reviews = read_edge_reviews(root)[0] if projection_pending else {}
        root_row = conn.execute("SELECT * FROM docs_meta WHERE doc_id = ?", (doc_id,)).fetchone()
        if not root_row or (not inc_nr and root_row["update_state"] == "needs_review"):
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found in index.", exit_code=EXIT_ERROR)

        explicit: list[dict[str, Any]] = []
        visited = {doc_id}
        frontier = [doc_id]
        nr_clause = "" if inc_nr else "AND d.update_state != 'needs_review'"

        def append_relation(row: sqlite3.Row, *, edge_direction: str, source_id: str, target_id: str) -> bool:
            edge_id = row["edge_id"] or stable_edge_id(source_id, str(row["relation_type"]), target_id)
            decision = reviews.get(edge_id) if projection_pending else None
            review_state = str((decision or {}).get("review_state") or row["graph_review_state"] or ("confirmed" if row["relation_status"] == "confirmed" else "draft"))
            resolution = row["graph_resolution_state"] or "resolved"
            effective_state = row["graph_effective_state"] or (
                "rejected" if review_state == "rejected" else "active" if resolution == "resolved" else "needs_review"
            )
            if effective_state == "rejected" and not include_rejected:
                return False
            peer_id = target_id if edge_direction == "out" else source_id
            item = {
                "direction": edge_direction,
                "relation_type": row["relation_type"],
                "relation_status": row["relation_status"],
                "relation_origin": row["relation_origin"],
                "target_doc_id": peer_id,
                "title": row["title"],
                "category": row["category"],
                "status": row["status"],
                "update_state": row["update_state"],
                "note": row["note"],
                "edge_id": edge_id,
                "review_state": review_state,
                "effective_state": effective_state,
            }
            if decision:
                item["reason"] = decision.get("reason")
                item["actor"] = decision.get("actor")
            explicit.append(item)
            if peer_id not in visited:
                visited.add(peer_id)
                next_frontier.append(peer_id)
            return True

        for _ in range(max(1, depth)):
            next_frontier: list[str] = []
            for cur_id in frontier:
                if direction in ("both", "out"):
                    out_rows = conn.execute(
                        f"""
                        SELECT r.relation_type, r.target_doc_id, r.note,
                               r.status AS relation_status, r.origin AS relation_origin,
                               ge.edge_id, ge.review_state AS graph_review_state,
                               ge.resolution_state AS graph_resolution_state, ge.effective_state AS graph_effective_state,
                               d.title, d.category, d.status, d.update_state
                        FROM doc_relations r
                        JOIN docs_meta d ON r.target_doc_id = d.doc_id
                        LEFT JOIN graph_edges ge ON ge.source_node_id = ('doc:' || r.source_doc_id)
                          AND ge.target_node_id = ('doc:' || r.target_doc_id) AND ge.predicate = r.relation_type
                        WHERE r.source_doc_id = ? {nr_clause}
                        """,
                        (cur_id,),
                    ).fetchall()
                    for r in out_rows:
                        append_relation(r, edge_direction="out", source_id=cur_id, target_id=str(r["target_doc_id"]))

                if direction in ("both", "in"):
                    in_rows = conn.execute(
                        f"""
                        SELECT r.relation_type, r.source_doc_id AS target_doc_id, r.note,
                               r.status AS relation_status, r.origin AS relation_origin,
                               ge.edge_id, ge.review_state AS graph_review_state,
                               ge.resolution_state AS graph_resolution_state, ge.effective_state AS graph_effective_state,
                               d.title, d.category, d.status, d.update_state
                        FROM doc_relations r
                        JOIN docs_meta d ON r.source_doc_id = d.doc_id
                        LEFT JOIN graph_edges ge ON ge.source_node_id = ('doc:' || r.source_doc_id)
                          AND ge.target_node_id = ('doc:' || r.target_doc_id) AND ge.predicate = r.relation_type
                        WHERE r.target_doc_id = ? {nr_clause}
                        """,
                        (cur_id,),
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
