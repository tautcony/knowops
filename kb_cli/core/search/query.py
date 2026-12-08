"""Read-only query engine: browse, scoped ripgrep search, revision-checked fetch, and expand."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy import exists, func, literal, or_, select
from sqlalchemy.orm import Session, aliased

from kb_cli.core.config import load_config, load_taxonomy, resolve_index_db_url
from kb_cli.core.doc_utils import find_doc_dir, read_source_code_for_meta
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.models.index import (
    CodeSymbol,
    DocEntity,
    DocsMeta,
    DocTag,
    GraphEdge,
    GraphEvidence,
    IndexMeta,
    SymbolTag,
)
from kb_cli.core.redact import redact_text
from kb_cli.core.db import chunked, index_db_file, is_sqlite_url, open_index_db, open_session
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


def _open_readonly_db(root: Path) -> tuple[Session, int | None]:
    return open_index_db(root, check_rebuild_state=True, read_only=True)


def query_docs_meta(
    session: Session,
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
) -> list[dict[str, Any]]:
    stmt = select(DocsMeta)
    use_group_by = False

    if tags:
        lower_tags = [t.lower() for t in tags]
        stmt = stmt.join(DocTag, DocsMeta.doc_id == DocTag.doc_id).where(DocTag.tag_lower.in_(lower_tags))
        use_group_by = True
        if tag_mode == "any":
            stmt = stmt.having(func.count(func.distinct(DocTag.tag_lower)) >= 1)
        else:
            stmt = stmt.having(func.count(func.distinct(DocTag.tag_lower)) == len(tags))

    if exclude_tags:
        lower_excl = [t.lower() for t in exclude_tags]
        stmt = stmt.where(~DocsMeta.doc_id.in_(select(DocTag.doc_id).where(DocTag.tag_lower.in_(lower_excl))))

    if entity:
        stmt = stmt.join(DocEntity, DocsMeta.doc_id == DocEntity.doc_id).where(
            DocEntity.entity_lower.like(f"%{entity.lower()}%")
        )

    if relation_direction not in {"in", "out", "both"}:
        raise KBError(code="INVALID_RELATION_DIRECTION", message="Relation direction must be in, out, or both.")
    if related_to or relation_types or relation_origins:
        require_graph_projection_ready(session)
        peer = aliased(DocsMeta)
        non_dep_cond = (
            None
            if include_deprecated
            else ~exists(
                select(1).where(
                    peer.status == "deprecated",
                    or_(
                        GraphEdge.source_node_id == func.concat(literal("doc:"), peer.doc_id),
                        GraphEdge.target_node_id == func.concat(literal("doc:"), peer.doc_id),
                    ),
                )
            )
        )
        doc_node_expr = func.concat(literal("doc:"), DocsMeta.doc_id)
        if relation_types or relation_origins:
            clauses: list[Any] = []
            if related_to:
                rel_node = f"doc:{related_to}"
                if relation_direction in ("in", "both"):
                    clauses.append((GraphEdge.source_node_id == doc_node_expr) & (GraphEdge.target_node_id == rel_node))
                if relation_direction in ("out", "both"):
                    clauses.append((GraphEdge.target_node_id == doc_node_expr) & (GraphEdge.source_node_id == rel_node))
            else:
                if relation_direction in ("out", "both"):
                    clauses.append(GraphEdge.source_node_id == doc_node_expr)
                if relation_direction in ("in", "both"):
                    clauses.append(GraphEdge.target_node_id == doc_node_expr)
            edge_conds: list[Any] = [GraphEdge.effective_state == "active", or_(*clauses)]
            if non_dep_cond is not None:
                edge_conds.append(non_dep_cond)
            if relation_types:
                edge_conds.append(GraphEdge.predicate.in_(relation_types))
            if relation_origins:
                filter_origins = origin_filter_values(relation_origins) or relation_origins
                edge_conds.append(
                    exists(
                        select(1).where(
                            GraphEvidence.edge_id == GraphEdge.edge_id,
                            GraphEvidence.origin.in_(filter_origins),
                        )
                    )
                )
            stmt = stmt.where(exists(select(1).where(*edge_conds)))
        elif related_to:
            rel_node = f"doc:{related_to}"
            out_q = select(func.substr(GraphEdge.target_node_id, 5)).where(
                GraphEdge.effective_state == "active",
                GraphEdge.source_node_id == rel_node,
                GraphEdge.target_node_id.like("doc:%"),
            )
            in_q = select(func.substr(GraphEdge.source_node_id, 5)).where(
                GraphEdge.effective_state == "active",
                GraphEdge.target_node_id == rel_node,
                GraphEdge.source_node_id.like("doc:%"),
            )
            if non_dep_cond is not None:
                out_q = out_q.where(non_dep_cond)
                in_q = in_q.where(non_dep_cond)
            if relation_direction == "out":
                stmt = stmt.where(DocsMeta.doc_id.in_(out_q))
            elif relation_direction == "in":
                stmt = stmt.where(DocsMeta.doc_id.in_(in_q))
            else:
                stmt = stmt.where(or_(DocsMeta.doc_id.in_(out_q), DocsMeta.doc_id.in_(in_q)))

    if categories:
        stmt = stmt.where(DocsMeta.category.in_(categories))
    if scenarios:
        stmt = stmt.where(DocsMeta.scenario.in_(scenarios))
    if owner:
        stmt = stmt.where(DocsMeta.owner == owner)
    if status:
        stmt = stmt.where(DocsMeta.status == status)
    elif not include_deprecated:
        stmt = stmt.where(DocsMeta.status != "deprecated")
    if update_state:
        stmt = stmt.where(DocsMeta.update_state == update_state)
    if llm_processing_state:
        stmt = stmt.where(DocsMeta.llm_processing_state == llm_processing_state)
    if source_id:
        stmt = stmt.where(DocsMeta.source_id == source_id)
    if query_text:
        like = f"%{query_text.lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(DocsMeta.title).like(like),
                func.lower(DocsMeta.doc_id).like(like),
                func.lower(DocsMeta.summary).like(like),
            )
        )

    if use_group_by:
        stmt = stmt.group_by(DocsMeta.doc_id)
    stmt = stmt.order_by(DocsMeta.category, DocsMeta.scenario, DocsMeta.doc_id)
    if limit is not None:
        stmt = stmt.limit(int(limit)).offset(int(offset))

    objs = session.execute(stmt).scalars().all()
    return [
        {
            "doc_id": d.doc_id,
            "path": d.path,
            "title": d.title,
            "category": d.category,
            "scenario": d.scenario,
            "summary": d.summary,
            "tags_json": d.tags_json,
            "entities_json": d.entities_json,
            "owner": d.owner,
            "status": d.status,
            "revision": d.revision,
            "update_state": d.update_state,
            "source_id": d.source_id,
            "source_type": d.source_type,
            "source_key": d.source_key,
            "content_hash": d.content_hash,
            "curated_notes": d.curated_notes,
            "llm_processing_state": d.llm_processing_state,
            "base_fingerprint": d.base_fingerprint,
            "source_file_path": d.source_file_path,
            "markdown_links_json": d.markdown_links_json,
            "updated_at": d.updated_at,
        }
        for d in objs
    ]


_filter_candidates = query_docs_meta


def _matching_symbols(
    session: Session,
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
    rows = session.execute(
        select(
            SymbolTag.symbol_id,
            SymbolTag.tag,
            CodeSymbol.doc_id,
            CodeSymbol.repo_id,
            CodeSymbol.file_path,
            CodeSymbol.lang,
            CodeSymbol.kind,
            CodeSymbol.qualified_name,
            CodeSymbol.name,
            CodeSymbol.start_line,
            CodeSymbol.end_line,
        ).join(CodeSymbol, CodeSymbol.symbol_id == SymbolTag.symbol_id)
    ).mappings().all()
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

    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", check=False)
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
            if relation_direction == "out":
                rel_cond = (GraphEdge.source_node_id == rel_node) & GraphEdge.target_node_id.like("doc:%")
            elif relation_direction == "in":
                rel_cond = (GraphEdge.target_node_id == rel_node) & GraphEdge.source_node_id.like("doc:%")
            else:
                rel_cond = ((GraphEdge.source_node_id == rel_node) & GraphEdge.target_node_id.like("doc:%")) | (
                    (GraphEdge.target_node_id == rel_node) & GraphEdge.source_node_id.like("doc:%")
                )
            related_rows = conn.execute(
                select(
                    func.substr(GraphEdge.source_node_id, 5).label("source_doc_id"),
                    func.substr(GraphEdge.target_node_id, 5).label("target_doc_id"),
                    GraphEdge.predicate.label("relation_type"),
                    GraphEdge.edge_id,
                    GraphEdge.effective_state,
                ).where(GraphEdge.effective_state == "active", rel_cond)
            ).mappings().all()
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

    root_resolved = root.resolve()
    file_map: dict[str, dict[str, Any]] = {}
    candidate_files: list[Path] = []
    for r in rows:
        ddir = root_resolved / r["path"]
        md_file = ddir / "doc.md"
        if md_file.is_file():
            file_map[str(md_file)] = r
            candidate_files.append(md_file)
        ext_file = ddir / "extraction.md"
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
    remaining_code_rows = [r for r in code_rows if r["doc_id"] not in hit_doc_ids]
    code_metas: dict[str, dict[str, Any]] = {}
    for r in remaining_code_rows:
        meta_path = root_resolved / r["path"] / "doc.meta.json"
        if meta_path.is_file():
            try:
                code_metas[r["doc_id"]] = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue

    if not regex and shutil.which("git") and remaining_code_rows:
        archive_dir = (root / "kb" / "sources" / "archive").resolve()
        git_groups: dict[tuple[Path, str], list[tuple[dict[str, Any], str]]] = {}
        non_git_rows: list[dict[str, Any]] = []
        for r in remaining_code_rows:
            meta = code_metas.get(r["doc_id"])
            if not meta:
                continue
            src = meta.get("source") or {}
            git_info = src.get("git") or {}
            commit_sha = str(git_info.get("commit_sha") or "").strip()
            file_path = str(git_info.get("file_path") or "").strip().lstrip("/")
            repo_url = str(git_info.get("repo_url") or "").strip()
            source_id = str(src.get("source_id") or "").strip()
            repo_cand: Path | None = None
            if src.get("source_type") == "git" and commit_sha and file_path:
                for cand in (
                    Path(repo_url) if repo_url else None,
                    (root / "kb" / "sources" / "git" / source_id) if source_id else None,
                ):
                    if cand is not None and cand.is_dir():
                        if not cand.resolve().is_relative_to(archive_dir):
                            repo_cand = cand
                            break
            if repo_cand is not None:
                git_groups.setdefault((repo_cand, commit_sha), []).append((r, file_path))
            else:
                non_git_rows.append(r)

        filtered_code_rows: list[dict[str, Any]] = list(non_git_rows)
        for (repo_cand, commit_sha), group_items in git_groups.items():
            matched_paths: set[str] | None = None
            grep_ok = True
            for term in terms:
                proc = subprocess.run(
                    ["git", "grep", "-l", "-I", "-F", "-e", term, commit_sha],
                    cwd=str(repo_cand),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if proc.returncode not in (0, 1):
                    grep_ok = False
                    break
                prefix = f"{commit_sha}:"
                term_paths: set[str] = set()
                for line in proc.stdout.splitlines():
                    p = line[len(prefix) :] if line.startswith(prefix) else line
                    if p.startswith("./"):
                        p = p[2:]
                    term_paths.add(p)
                matched_paths = term_paths if matched_paths is None else (matched_paths & term_paths)
                if not matched_paths:
                    break
            if not grep_ok:
                filtered_code_rows.extend(r for r, _ in group_items)
            elif matched_paths:
                for r, fp in group_items:
                    if fp.lstrip("./") in matched_paths:
                        filtered_code_rows.append(r)
        remaining_code_rows = filtered_code_rows

    for r in remaining_code_rows:
        meta = code_metas.get(r["doc_id"])
        if not meta:
            continue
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
    url = resolve_index_db_url(root)
    gen_id = None
    if not is_sqlite_url(url) or index_db_file(root).is_file():
        try:
            sess = open_session(url, read_only=True)
            try:
                gen_val = sess.execute(
                    select(IndexMeta.value).where(IndexMeta.key == "generation_id")
                ).scalar_one_or_none()
                gen_id = int(gen_val) if gen_val is not None else None
            finally:
                sess.close()
        except Exception:
            gen_id = None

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
    session, gen_id = _open_readonly_db(root)
    try:
        require_graph_projection_ready(session)
        root_row = session.execute(select(DocsMeta).where(DocsMeta.doc_id == doc_id)).scalar_one_or_none()
        if not root_row:
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found in index.", exit_code=EXIT_ERROR)

        explicit: list[dict[str, Any]] = []
        visited = {doc_id}
        seen_edges: set[str] = set()
        frontier = [doc_id]

        def append_relation(row: Any, *, edge_direction: str, source_id: str, target_id: str, hop_num: int, origin_doc_id: str) -> bool:
            edge_id = str(row["edge_id"])
            if edge_id in seen_edges:
                return False
            edge_meta = json.loads(row["edge_json"])
            review_state = str(row["graph_review_state"])
            effective_state = str(row["graph_effective_state"])
            if effective_state == "rejected" and not include_rejected:
                return False
            seen_edges.add(edge_id)
            origins = canonicalize_origins(edge_meta.get("origins") or [])
            peer_id = target_id if edge_direction == "out" else source_id
            item = {
                "hop": hop_num,
                "from_doc_id": origin_doc_id,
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

        for hop_idx in range(1, max(1, depth) + 1):
            next_frontier: list[str] = []
            for cur_id in frontier:
                cur_node = f"doc:{cur_id}"
                if direction in ("both", "out"):
                    out_stmt = (
                        select(
                            GraphEdge.predicate.label("relation_type"),
                            func.substr(GraphEdge.target_node_id, 5).label("target_doc_id"),
                            GraphEdge.edge_id,
                            GraphEdge.edge_json,
                            GraphEdge.review_state.label("graph_review_state"),
                            GraphEdge.resolution_state.label("graph_resolution_state"),
                            GraphEdge.effective_state.label("graph_effective_state"),
                            DocsMeta.title,
                            DocsMeta.category,
                            DocsMeta.status,
                            DocsMeta.update_state,
                        )
                        .join(DocsMeta, func.substr(GraphEdge.target_node_id, 5) == DocsMeta.doc_id)
                        .where(
                            GraphEdge.source_node_id == cur_node,
                            GraphEdge.target_node_id.like("doc:%"),
                        )
                    )
                    if not include_deprecated:
                        out_stmt = out_stmt.where(DocsMeta.status != "deprecated")
                    for r in session.execute(out_stmt).mappings().all():
                        append_relation(r, edge_direction="out", source_id=cur_id, target_id=str(r["target_doc_id"]), hop_num=hop_idx, origin_doc_id=cur_id)

                if direction in ("both", "in"):
                    in_stmt = (
                        select(
                            GraphEdge.predicate.label("relation_type"),
                            func.substr(GraphEdge.source_node_id, 5).label("target_doc_id"),
                            GraphEdge.edge_id,
                            GraphEdge.edge_json,
                            GraphEdge.review_state.label("graph_review_state"),
                            GraphEdge.resolution_state.label("graph_resolution_state"),
                            GraphEdge.effective_state.label("graph_effective_state"),
                            DocsMeta.title,
                            DocsMeta.category,
                            DocsMeta.status,
                            DocsMeta.update_state,
                        )
                        .join(DocsMeta, func.substr(GraphEdge.source_node_id, 5) == DocsMeta.doc_id)
                        .where(
                            GraphEdge.target_node_id == cur_node,
                            GraphEdge.source_node_id.like("doc:%"),
                        )
                    )
                    if not include_deprecated:
                        in_stmt = in_stmt.where(DocsMeta.status != "deprecated")
                    for r in session.execute(in_stmt).mappings().all():
                        append_relation(r, edge_direction="in", source_id=str(r["target_doc_id"]), target_id=str(cur_id), hop_num=hop_idx, origin_doc_id=cur_id)
            frontier = next_frontier
            if not frontier:
                break

        candidates: list[dict[str, Any]] = []
        if include_entity_candidates:
            e1 = aliased(DocEntity)
            e2 = aliased(DocEntity)
            cand_rows = session.execute(
                select(
                    e2.entity,
                    e2.doc_id.label("target_doc_id"),
                    DocsMeta.title,
                    DocsMeta.category,
                )
                .distinct()
                .select_from(e1)
                .join(e2, (e1.entity_lower == e2.entity_lower) & (e1.doc_id != e2.doc_id))
                .join(DocsMeta, e2.doc_id == DocsMeta.doc_id)
                .where(e1.doc_id == doc_id)
                .limit(50)
            ).mappings().all()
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
        session.close()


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
    from kb_cli.core.config import load_taxonomy, resolve_index_db_url
    from kb_cli.core.db import index_db_file, is_sqlite_url
    from kb_cli.core.tags import _labels_by_tag, tag_value

    if is_sqlite_url(resolve_index_db_url(root)) and not index_db_file(root).is_file():
        return {"index_ready": False, "namespaces": {}, "generation_id": None}

    taxonomy = load_taxonomy(root)
    tag_params = resolve_tag_params(root, tags=tags, preset=preset, tag_mode=tag_mode)
    try:
        session, gen_id = _open_readonly_db(root)
    except KBError:
        return {"index_ready": False, "namespaces": {}, "generation_id": None}

    try:
        rows = _filter_candidates(
            session,
            categories=categories,
            scenarios=scenarios,
            tags=tag_params["tags"],
            tag_mode=tag_params["tag_mode"],
            exclude_tags=tag_params["exclude_tags"],
            status=status,
        )
        doc_ids = [r["doc_id"] for r in rows]

        doc_counts: dict[tuple[str, str], int] = {}
        for batch in chunked(doc_ids):
            for namespace, tag, count in session.execute(
                select(DocTag.namespace, DocTag.tag, func.count())
                .where(DocTag.doc_id.in_(batch))
                .group_by(DocTag.namespace, DocTag.tag)
            ).all():
                doc_counts[(namespace, tag)] = doc_counts.get((namespace, tag), 0) + int(count)

        symbol_counts: dict[tuple[str, str], int] = {}
        for batch in chunked(doc_ids):
            for namespace, tag, count in session.execute(
                select(SymbolTag.namespace, SymbolTag.tag, func.count(func.distinct(SymbolTag.symbol_id)))
                .join(CodeSymbol, CodeSymbol.symbol_id == SymbolTag.symbol_id)
                .where(CodeSymbol.doc_id.in_(batch))
                .group_by(SymbolTag.namespace, SymbolTag.tag)
            ).all():
                symbol_counts[(namespace, tag)] = symbol_counts.get((namespace, tag), 0) + int(count)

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
        session.close()
