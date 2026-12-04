"""Read-only query engine: browse, scoped ripgrep search, revision-checked fetch, and expand."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_config
from kb_cli.core.doc_utils import find_doc_dir, read_source_code_for_meta
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.extraction.state import compute_llm_processing_state
from kb_cli.core.redact import redact_text
from kb_cli.core.search.index import index_db_path
from kb_cli.core.pipeline.meta import extract_sections


def resolve_include_needs_review(root: Path, flag: bool | None) -> bool:
    if flag is not None:
        return flag
    cfg = load_config(root)
    return bool((cfg.get("search") or {}).get("include_needs_review", True))


def _open_readonly_db(root: Path) -> tuple[sqlite3.Connection, int | None]:
    db_path = index_db_path(root)
    if not db_path.is_file():
        raise KBError(
            code="INDEX_NOT_READY",
            message="Index database not found. Run 'kb-cli index' or 'kb-cli pipeline run' first.",
            exit_code=EXIT_ERROR,
        )
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT value FROM index_meta WHERE key = 'rebuild_state'").fetchone()
    if row and row["value"] == "in_progress":
        conn.close()
        raise KBError(code="INDEX_REBUILDING", message="Index rebuild is currently in progress.", exit_code=EXIT_ERROR)
    gen_row = conn.execute("SELECT value FROM index_meta WHERE key = 'generation_id'").fetchone()
    gen_id = int(gen_row["value"]) if gen_row else None
    return conn, gen_id


def _filter_candidates(
    conn: sqlite3.Connection,
    *,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    tag_type: str | None = None,
    tags: list[str] | None = None,
    owner: str | None = None,
    status: str | None = None,
    entity: str | None = None,
    related_to: str | None = None,
    include_needs_review: bool = True,
) -> list[sqlite3.Row]:
    sql = "SELECT DISTINCT d.* FROM docs_meta d"
    joins: list[str] = []
    where: list[str] = []
    params: list[Any] = []

    if tags:
        joins.append("JOIN doc_tags dt ON d.doc_id = dt.doc_id")
        placeholders = ",".join("?" for _ in tags)
        where.append(f"dt.tag_lower IN ({placeholders})")
        params.extend(t.lower() for t in tags)

    if entity:
        joins.append("JOIN doc_entities de ON d.doc_id = de.doc_id")
        where.append("de.entity_lower LIKE ?")
        params.append(f"%{entity.lower()}%")

    if related_to:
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

    full_sql = sql
    if joins:
        full_sql += " " + " ".join(joins)
    if where:
        full_sql += " WHERE " + " AND ".join(where)
    full_sql += " ORDER BY d.category, d.scenario, d.doc_id"
    return conn.execute(full_sql, params).fetchall()


def browse_docs(
    root: Path,
    *,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    tag_type: str | None = None,
    tags: list[str] | None = None,
    owner: str | None = None,
    status: str | None = None,
    include_needs_review: bool | None = None,
) -> tuple[dict[str, Any], int | None]:
    inc_nr = resolve_include_needs_review(root, include_needs_review)
    conn, gen_id = _open_readonly_db(root)
    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tag_type=tag_type,
            tags=tags,
            owner=owner,
            status=status,
            include_needs_review=inc_nr,
        )
        docs = [
            {
                "doc_id": r["doc_id"],
                "title": r["title"],
                "category": r["category"],
                "scenario": r["scenario"],
                "summary": r["summary"],
                "status": r["status"],
                "update_state": r["update_state"],
                "revision": r["revision"],
                "owner": r["owner"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
        return {
            "total": len(docs),
            "include_needs_review": inc_nr,
            "docs": docs,
        }, gen_id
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
    cmd.append(pattern)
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
    entity: str | None = None,
    related_to: str | None = None,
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

    inc_nr = resolve_include_needs_review(root, include_needs_review)
    conn, gen_id = _open_readonly_db(root)
    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tag_type=tag_type,
            tags=tags,
            entity=entity,
            related_to=related_to,
            status=status,
            include_needs_review=inc_nr,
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
        raw_text, origin = read_source_code_for_meta(root, meta)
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

    return {
        "query": query,
        "mode": "regex" if regex else "scoped_rg",
        "candidate_docs": len(candidate_files),
        "include_needs_review": inc_nr,
        "hits": hits,
    }, gen_id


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
        raw_text, origin_label = read_source_code_for_meta(root, meta)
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
    db_path = index_db_path(root)
    gen_id = None
    if db_path.is_file():
        conn = sqlite3.connect(str(db_path))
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
    include_needs_review: bool | None = None,
) -> tuple[dict[str, Any], int | None]:
    inc_nr = resolve_include_needs_review(root, include_needs_review)
    conn, gen_id = _open_readonly_db(root)
    try:
        root_row = conn.execute("SELECT * FROM docs_meta WHERE doc_id = ?", (doc_id,)).fetchone()
        if not root_row or (not inc_nr and root_row["update_state"] == "needs_review"):
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found in index.", exit_code=EXIT_ERROR)

        explicit: list[dict[str, Any]] = []
        visited = {doc_id}
        frontier = [doc_id]
        nr_clause = "" if inc_nr else "AND d.update_state != 'needs_review'"

        for _ in range(max(1, depth)):
            next_frontier: list[str] = []
            for cur_id in frontier:
                if direction in ("both", "out"):
                    out_rows = conn.execute(
                        f"""
                        SELECT r.relation_type, r.target_doc_id, r.note, d.title, d.category, d.status, d.update_state
                        FROM doc_relations r
                        JOIN docs_meta d ON r.target_doc_id = d.doc_id
                        WHERE r.source_doc_id = ? {nr_clause}
                        """,
                        (cur_id,),
                    ).fetchall()
                    for r in out_rows:
                        explicit.append(
                            {
                                "direction": "out",
                                "relation_type": r["relation_type"],
                                "target_doc_id": r["target_doc_id"],
                                "title": r["title"],
                                "category": r["category"],
                                "status": r["status"],
                                "update_state": r["update_state"],
                                "note": r["note"],
                            }
                        )
                        if r["target_doc_id"] not in visited:
                            visited.add(r["target_doc_id"])
                            next_frontier.append(r["target_doc_id"])

                if direction in ("both", "in"):
                    in_rows = conn.execute(
                        f"""
                        SELECT r.relation_type, r.source_doc_id AS target_doc_id, r.note, d.title, d.category, d.status, d.update_state
                        FROM doc_relations r
                        JOIN docs_meta d ON r.source_doc_id = d.doc_id
                        WHERE r.target_doc_id = ? {nr_clause}
                        """,
                        (cur_id,),
                    ).fetchall()
                    for r in in_rows:
                        explicit.append(
                            {
                                "direction": "in",
                                "relation_type": r["relation_type"],
                                "target_doc_id": r["target_doc_id"],
                                "title": r["title"],
                                "category": r["category"],
                                "status": r["status"],
                                "update_state": r["update_state"],
                                "note": r["note"],
                            }
                        )
                        if r["target_doc_id"] not in visited:
                            visited.add(r["target_doc_id"])
                            next_frontier.append(r["target_doc_id"])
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
