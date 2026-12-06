"""Document, catalog, search, CodeGraph, sync, upload, merge, and validation HTTP APIs."""

from __future__ import annotations

import difflib
import getpass
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
from tempfile import mkdtemp
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from kb_cli.core.search.codegraph import get_doc_codegraph, query_codegraph, suggest_doc_relations
from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, sha256_text, utc_now_iso
from kb_cli.core.extraction.state import (
    strip_extraction_section,
)
from kb_cli.core.extraction.publication import merge_extraction_job
from kb_cli.core.extraction.validator import render_extraction_section
from kb_cli.core.envelope import KBError
from kb_cli.core.db import index_db_file, open_index_db
from kb_cli.core.search.index import _compute_llm_processing_state, run_index
from kb_cli.core.search.knowledge_graph import (
    canonical_origin,
    canonicalize_origins,
    clear_edge_review,
    graph_projection_is_pending,
    load_edge_reviews,
    read_edge_reviews,
    save_edge_review,
    stable_edge_id,
    stable_node_edge_id,
)
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.merge_review import merge_doc, set_review_status
from kb_cli.core.pipeline.meta import extract_sections
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.search.query import (
    _matching_symbols,
    fetch_doc,
    resolve_include_needs_review,
    resolve_tag_params,
    search_docs,
)
from kb_cli.core.redact import detect_unredacted_secrets
from kb_cli.core.tags import list_tag_catalog, tag_facets, validate_tag
from kb_cli.core.pipeline.sources import compute_degraded_sources, get_source_status, list_sources, load_sync_state
from kb_cli.core.pipeline.update import update_document
from kb_cli.web.relations import relation_provenance
from kb_cli.web.sync_jobs import (
    create_sync_job,
    get_sync_job,
    list_sync_jobs,
    run_sync_job_sync,
    start_sync_job_background,
)
from kb_cli.core.pipeline.validate import validate_docs
from kb_cli.web.extraction_store import extraction_job_dir, open_jobs_db, row_to_job

EXTRACTMENT_START = "<!-- kb-cli:extraction:start -->"
EXTRACTMENT_END = "<!-- kb-cli:extraction:end -->"
DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB

router = APIRouter(prefix="/api", tags=["docs"])


class DocUpdateRequest(BaseModel):
    expected_revision: int
    content: str | None = None
    title: str | None = None
    category: str | None = None
    scenario: str | None = None
    tags: list[str] | None = None
    owner: str | None = None
    status: str | None = None
    lock_human_edits: bool | None = None
    curated_notes: str | None = None
    extra_tags: list[str] | None = None
    excluded_tags: list[str] | None = None
    llm_tags: list[str] | None = None


class DocMergeRequest(BaseModel):
    expected_revision: int
    action: str = Field(default="accept_proposed")  # accept_proposed | keep_human | custom | accept_candidate | reject_candidate
    job_id: str | None = None
    merged_content: str | None = None


class GovernanceRunRequest(BaseModel):
    doc_id: str | None = None
    source_id: str | None = None
    stage: str = "all"  # all | validate | index


def _root(request: Request) -> Path:
    return Path(request.app.state.workspace_root)


def _open_doc_index_readonly(root: Path) -> tuple[Any, int | None]:
    """Read the index, taking an exclusive lock only when a schema migration is needed."""
    try:
        return open_index_db(root, read_only=True)
    except KBError as exc:
        if exc.code != "INDEX_NOT_READY":
            raise
    with workspace_lock(root, exclusive=True):
        conn, _ = open_index_db(root)
        conn.close()
    return open_index_db(root, read_only=True)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _sanitize_upload_filename(raw_name: str | None) -> str:
    if not raw_name or "\x00" in raw_name:
        raise HTTPException(status_code=400, detail={"code": "INVALID_FILENAME", "message": "Invalid upload filename."})
    normalized = raw_name.replace("\\", "/")
    if "/" in normalized or ".." in normalized:
        raise HTTPException(
            status_code=400,
            detail={"code": "PATH_TRAVERSAL", "message": "Filename must not contain path separators or '..'."},
        )
    name = PurePosixPath(normalized).name
    if not name or name in (".", ".."):
        raise HTTPException(status_code=400, detail={"code": "INVALID_FILENAME", "message": "Invalid upload filename."})
    return name


def _extract_extraction_block(md_text: str) -> str | None:
    pattern = re.compile(
        rf"{re.escape(EXTRACTMENT_START)}[\s\S]*?{re.escape(EXTRACTMENT_END)}",
        re.MULTILINE,
    )
    m = pattern.search(md_text)
    return m.group(0) if m else None


def _strip_extraction_block(md_text: str) -> str:
    pattern = re.compile(
        rf"\n*{re.escape(EXTRACTMENT_START)}[\s\S]*?{re.escape(EXTRACTMENT_END)}\n*",
        re.MULTILINE,
    )
    return pattern.sub("", md_text).rstrip()


def _assert_no_secrets(text: str) -> None:
    findings = detect_unredacted_secrets(text)
    if findings:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "REDACTION_LEAK",
                "message": "Unredacted secrets detected; persistence blocked.",
                "findings": [
                    {"rule_type": f.rule_type, "line_no": f.line_no, "snippet": f.snippet}
                    for f in findings
                ],
            },
        )


def _normalize_api_tags(tags: list[str], taxonomy: dict[str, Any]) -> list[str]:
    """Alias-normalize user-supplied tags, rejecting malformed/closed-namespace values."""
    out: list[str] = []
    for raw in tags:
        text = str(raw or "").strip()
        if not text:
            continue
        _assert_no_secrets(text)
        ok, norm, reason = validate_tag(text, taxonomy)
        if not ok or not norm:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_TAG", "message": f"Invalid tag '{text}': {reason}"},
            )
        if norm not in out:
            out.append(norm)
    return out


def _doc_tag_details(root: Path, doc_id: str, meta: dict[str, Any]) -> dict[str, Any]:
    """Return origin-annotated tag groups plus merged effective tags."""
    curated = meta.get("curated") or {}
    details: dict[str, Any] = {
        "rule_tags": [],
        "ast_tags": [],
        "llm_tags": list(meta.get("llm_tags") or []),
        "extra_tags": list(curated.get("extra_tags") or []),
        "excluded_tags": list(curated.get("excluded_tags") or []),
        "effective_tags": [],
        "symbol_tags": [],
    }
    if not index_db_file(root).is_file():
        details["effective_tags"] = list(
            dict.fromkeys(details["rule_tags"] + details["llm_tags"] + details["extra_tags"])
        )
        return details

    origin_field = {"rule": "rule_tags", "ast": "ast_tags", "llm": "llm_tags", "curated": "extra_tags"}
    conn, _ = open_index_db(root)
    try:
        for row in conn.execute("SELECT tag, origin FROM doc_tags WHERE doc_id = ? ORDER BY tag", (doc_id,)):
            field = origin_field.get(str(row["origin"]))
            if field and row["tag"] not in details[field]:
                details[field].append(row["tag"])
            if row["tag"] not in details["effective_tags"]:
                details["effective_tags"].append(row["tag"])
        details["symbol_tags"] = [
            r[0]
            for r in conn.execute(
                """
                SELECT DISTINCT st.tag FROM symbol_tags st
                JOIN code_symbols s ON s.symbol_id = st.symbol_id
                WHERE s.doc_id = ? ORDER BY st.tag
                """,
                (doc_id,),
            ).fetchall()
        ]
    finally:
        conn.close()
    return details


@router.get("/sources")
def api_get_sources(request: Request) -> dict[str, Any]:
    root = _root(request)
    sources = list_sources(root)
    status = get_source_status(root)
    degraded = compute_degraded_sources(root)
    state_sources = (load_sync_state(root).get("sources") or {})
    enriched = []
    status_list = status.get("sources", []) if isinstance(status, dict) else (status or [])
    status_by_id = {s["source_id"]: s for s in status_list if isinstance(s, dict) and "source_id" in s}
    for src in sources:
        sid = src.get("source_id") or src.get("id")
        stype = src.get("source_type") or src.get("type")
        st = status_by_id.get(sid, {})
        raw_st = state_sources.get(sid, {})
        enriched.append(
            {
                **src,
                "id": sid,
                "source_id": sid,
                "type": stype,
                "source_type": stype,
                "fetched_commit_sha": st.get("fetched_commit_sha"),
                "processed_commit_sha": st.get("processed_commit_sha"),
                "last_sync_at": st.get("last_sync_at"),
                "last_error": st.get("last_error"),
                "unsupported_count": st.get("unsupported_count", 0),
                "unsupported_files": raw_st.get("unsupported_files", []),
                "pending_merge_count": st.get("pending_merge_count", 0),
                "failed_count": st.get("failed_count", 0),
                "done_count": st.get("done_count", 0),
            }
        )
    return {"sources": enriched, "degraded_sources": degraded}


@router.post("/sources/{source_id}/sync")
def api_sync_source(request: Request, source_id: str, full: bool = False) -> dict[str, Any]:
    root = _root(request)
    job = create_sync_job(root, source_id=source_id, full=full)
    payload = run_sync_job_sync(root, job_id=job["job_id"], source_id=source_id, full=full)
    return {**payload, "job_id": job["job_id"]}


@router.post("/sources/{source_id}/sync/jobs", status_code=202)
def api_enqueue_sync_job(request: Request, source_id: str, full: bool = False) -> dict[str, Any]:
    root = _root(request)
    sources = list_sources(root)
    if not any(s.get("source_id") == source_id for s in sources):
        raise HTTPException(
            status_code=404,
            detail={"code": "SOURCE_NOT_FOUND", "message": f"Source '{source_id}' not found."},
        )
    job = start_sync_job_background(root, source_id=source_id, full=full)
    return {"ok": True, "job": job}


@router.get("/sources/sync/jobs")
def api_list_sync_jobs(
    request: Request,
    source_id: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    limit: int | None = Query(default=None, ge=1, le=100),
    offset: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    root = _root(request)
    eff_limit = limit if limit is not None else page_size
    eff_offset = offset if offset is not None else (page - 1) * eff_limit
    items, total = list_sync_jobs(root, source_id=source_id, limit=eff_limit, offset=eff_offset)
    return {
        "total": total,
        "page": page,
        "page_size": eff_limit,
        "jobs": items,
    }


@router.get("/sources/sync/jobs/{job_id}")
def api_get_sync_job(request: Request, job_id: str) -> dict[str, Any]:
    root = _root(request)
    job = get_sync_job(root, job_id)
    if not job:
        raise HTTPException(
            status_code=404,
            detail={"code": "SYNC_JOB_NOT_FOUND", "message": f"Sync job '{job_id}' not found."},
        )
    return {"job": job}


@router.post("/sources/{source_id}/upload")
async def api_upload_source_file(
    request: Request,
    source_id: str,
    file: UploadFile = File(...),
    full: bool = False,
) -> dict[str, Any]:
    root = _root(request)
    sources = list_sources(root)
    src = next((s for s in sources if s.get("source_id") == source_id), None)
    if not src:
        raise HTTPException(
            status_code=404,
            detail={"code": "SOURCE_NOT_FOUND", "message": f"Source '{source_id}' not found."},
        )
    stype = src.get("source_type")
    if stype not in ("upload", "local_dir"):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_SOURCE_TYPE",
                "message": f"Source '{source_id}' has type '{stype}', which does not support file upload.",
            },
        )

    safe_name = _sanitize_upload_filename(file.filename)
    cfg = load_config(root)
    max_mb = int((cfg.get("web") or {}).get("max_upload_mb", 20))
    max_bytes = max_mb * 1024 * 1024

    content = await file.read()
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail={"code": "FILE_TOO_LARGE", "message": f"File exceeds max upload size ({max_mb} MB)."},
        )

    raw_dir = Path(src.get("path") or f"kb/sources/files/{source_id}")
    upload_dir = raw_dir if raw_dir.is_absolute() else (root / raw_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = (upload_dir / safe_name).resolve()
    if not str(target).startswith(str(upload_dir.resolve()) + os.sep):
        raise HTTPException(status_code=400, detail={"code": "PATH_TRAVERSAL", "message": "Invalid upload target path."})
    with workspace_lock(root, exclusive=True):
        target.write_bytes(content)
    try:
        result = run_pipeline(root, source_id=source_id, full=full)
        return {"ok": True, "source_id": source_id, "filename": safe_name, "pending_merge": [], **result}
    except KBError as exc:
        if exc.code == "HUMAN_LOCK_CONFLICT":
            details = exc.details or {}
            proposed = (details.get("meta") or {}).get("proposed") or []
            return {
                "ok": True,
                "source_id": source_id,
                "filename": safe_name,
                "pending_merge": proposed,
                "warning": exc.message,
                **details,
            }
        raise


@router.get("/catalog")
def api_get_catalog(
    request: Request,
    category: str | None = None,
    scenario: str | None = None,
    tag_type: str | None = None,
    tags: str | None = None,
    tag_mode: str | None = None,
    exclude_tags: str | None = None,
    preset: str | None = None,
    include_symbols: bool = False,
    owner: str | None = None,
    status: str | None = None,
    update_state: str | None = None,
    llm_processing_state: str | None = None,
    source_id: str | None = None,
    include_needs_review: bool | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    root = _root(request)
    taxonomy = load_taxonomy(root)
    inc_nr = resolve_include_needs_review(root, include_needs_review)
    db_path = index_db_file(root)
    if not db_path.is_file():
        return {
            "total": 0,
            "docs": [],
            "taxonomy": taxonomy,
            "index_ready": False,
            "presets": list_tag_catalog(root)["presets"],
        }

    tag_params = resolve_tag_params(
        root,
        tags=[t.strip() for t in tags.split(",") if t.strip()] if tags else None,
        exclude_tags=[t.strip() for t in exclude_tags.split(",") if t.strip()] if exclude_tags else None,
        preset=preset,
        tag_mode=tag_mode,
    )
    conn, _ = open_index_db(root)
    try:
        sql = "SELECT d.* FROM docs_meta d"
        joins: list[str] = []
        where: list[str] = []
        params: list[Any] = []
        having: str | None = None
        having_params: list[Any] = []

        tag_list = tag_params["tags"]
        if tag_list:
            joins.append("JOIN doc_tags dt ON d.doc_id = dt.doc_id")
            ph = ",".join("?" for _ in tag_list)
            where.append(f"dt.tag_lower IN ({ph})")
            params.extend(t.lower() for t in tag_list)
            if tag_params["tag_mode"] == "any":
                having = "COUNT(DISTINCT dt.tag_lower) >= 1"
            else:
                having = "COUNT(DISTINCT dt.tag_lower) = ?"
                having_params.append(len(tag_list))

        excluded = tag_params["exclude_tags"]
        if excluded:
            ph = ",".join("?" for _ in excluded)
            where.append(f"d.doc_id NOT IN (SELECT doc_id FROM doc_tags WHERE tag_lower IN ({ph}))")
            params.extend(t.lower() for t in excluded)

        if category:
            where.append("d.category = ?")
            params.append(category)
        if scenario:
            where.append("d.scenario = ?")
            params.append(scenario)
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
        if update_state:
            where.append("d.update_state = ?")
            params.append(update_state)
        elif not inc_nr:
            where.append("d.update_state != 'needs_review'")
        if source_id:
            where.append("d.source_id = ?")
            params.append(source_id)
        if llm_processing_state:
            where.append("d.llm_processing_state = ?")
            params.append(llm_processing_state)

        full_sql = sql + (" " + " ".join(joins) if joins else "") + (" WHERE " + " AND ".join(where) if where else "")
        if having:
            full_sql += f" GROUP BY d.doc_id HAVING {having}"
            params.extend(having_params)
        full_sql += " ORDER BY d.category, d.scenario, d.doc_id"
        rows = conn.execute(full_sql, params).fetchall()

        docs = []
        for r in rows:
            llm_state = r["llm_processing_state"]
            docs.append(
                {
                    "doc_id": r["doc_id"],
                    "path": r["path"],
                    "title": r["title"],
                    "category": r["category"],
                    "scenario": r["scenario"],
                    "summary": r["summary"],
                    "tag_type": r["tag_type"],
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "entities": json.loads(r["entities_json"] or "[]"),
                    "owner": r["owner"],
                    "status": r["status"],
                    "revision": r["revision"],
                    "update_state": r["update_state"],
                    "source_id": r["source_id"],
                    "source_type": r["source_type"],
                    "source_path": r["source_key"],
                    "llm_processing_state": llm_state,
                    "updated_at": r["updated_at"],
                }
            )
        total = len(docs)
        if page is not None and page_size is not None and page_size > 0:
            p = max(1, page)
            start = (p - 1) * page_size
            docs = docs[start : start + page_size]
        payload: dict[str, Any] = {
            "total": total,
            "docs": docs,
            "taxonomy": taxonomy,
            "index_ready": True,
            "tag_mode": tag_params["tag_mode"],
            "applied_tags": tag_params["tags"],
            "excluded_tags": tag_params["exclude_tags"],
            # Canonical preset order (需求分析 → 编码 → 测试 → 运维) for the perspective switcher.
            "presets": list_tag_catalog(root)["presets"],
        }
        if preset:
            payload["preset"] = preset
        if include_symbols:
            payload["symbols"] = _matching_symbols(
                conn,
                tags=tag_params["tags"],
                tag_mode=tag_params["tag_mode"],
                exclude_tags=tag_params["exclude_tags"],
            )
        return payload
    finally:
        conn.close()


@router.get("/search")
def api_search(
    request: Request,
    q: str = Query(..., min_length=1),
    category: str | None = None,
    scenario: str | None = None,
    tag_type: str | None = None,
    tags: str | None = None,
    tag_mode: str | None = None,
    exclude_tags: str | None = None,
    preset: str | None = None,
    include_symbols: bool = False,
    owner: str | None = None,
    status: str | None = None,
    entity: str | None = None,
    related_to: str | None = None,
    relation_type: str | None = None,
    relation_origin: str | None = None,
    relation_direction: str = "both",
    regex: bool = False,
    limit: int = 20,
    include_needs_review: bool | None = None,
) -> dict[str, Any]:
    root = _root(request)
    cats = [c.strip() for c in category.split(",") if c.strip()] if category else None
    scns = [s.strip() for s in scenario.split(",") if s.strip()] if scenario else None
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
    with workspace_lock(root):
        data, gen_id = search_docs(
            root,
            query=q,
            categories=cats,
            scenarios=scns,
            tag_type=tag_type,
            tags=tag_list,
            tag_mode=tag_mode,
            exclude_tags=[t.strip() for t in exclude_tags.split(",") if t.strip()] if exclude_tags else None,
            preset=preset,
            include_symbols=include_symbols,
            owner=owner,
            status=status,
            entity=entity,
            related_to=related_to,
            relation_types=[t.strip() for t in relation_type.split(",") if t.strip()] if relation_type else None,
            relation_origins=[t.strip() for t in relation_origin.split(",") if t.strip()] if relation_origin else None,
            relation_direction=relation_direction,
            regex=regex,
            top_k=limit,
            include_needs_review=include_needs_review,
        )
    return {"generation_id": gen_id, "degraded_sources": compute_degraded_sources(root), **data}


@router.get("/tags/facets")
def api_tag_facets(
    request: Request,
    category: str | None = None,
    scenario: str | None = None,
    status: str | None = None,
    preset: str | None = None,
    tags: str | None = None,
    tag_mode: str | None = None,
    include_needs_review: bool | None = None,
) -> dict[str, Any]:
    root = _root(request)
    return tag_facets(
        root,
        categories=[c.strip() for c in category.split(",") if c.strip()] if category else None,
        scenarios=[s.strip() for s in scenario.split(",") if s.strip()] if scenario else None,
        status=status,
        preset=preset,
        tags=[t.strip() for t in tags.split(",") if t.strip()] if tags else None,
        tag_mode=tag_mode,
        include_needs_review=include_needs_review,
    )


def _resolve_job_candidate_markdown(
    root: Path,
    *,
    doc_id: str,
    job: dict[str, Any],
    base_md: str,
) -> str | None:
    cpath_val = job.get("candidate_path")
    if cpath_val:
        cpath = Path(cpath_val)
        if cpath.is_file():
            return cpath.read_text(encoding="utf-8")
    sdir = Path(job["snapshot_dir"]) if job.get("snapshot_dir") else extraction_job_dir(root, job["job_id"])
    md_cand = sdir / "candidate.md"
    if md_cand.is_file():
        return md_cand.read_text(encoding="utf-8")
    json_cand = sdir / "candidate.validated.json"
    if json_cand.is_file():
        candidate = json.loads(json_cand.read_text(encoding="utf-8"))
        enh_block = render_extraction_section(
            candidate,
            job_id=job["job_id"],
            profile_id=job["profile_id"],
            profile_version=job["profile_version"],
            doc_id=doc_id,
            base_fingerprint=job["base_fingerprint"],
        )
        return f"{enh_block.rstrip()}\n"
    return None


@router.get("/docs/{doc_id}")
def api_get_doc(request: Request, doc_id: str, include_rejected: bool = False) -> dict[str, Any]:
    root = _root(request)
    ddir = find_doc_dir(root, doc_id)
    if not ddir or not (ddir / "doc.meta.json").is_file():
        raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": f"Document '{doc_id}' not found."})

    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    content = (ddir / "doc.md").read_text(encoding="utf-8") if (ddir / "doc.md").is_file() else ""
    prop_md_path = ddir / "doc.md.proposed"
    prop_meta_path = ddir / "doc.meta.proposed.json"
    proposed_md = prop_md_path.read_text(encoding="utf-8") if prop_md_path.is_file() else None
    proposed_meta = json.loads(prop_meta_path.read_text(encoding="utf-8")) if prop_meta_path.is_file() else None

    outgoing: list[dict[str, Any]] = []
    incoming: list[dict[str, Any]] = []
    projection_pending = False
    review_warning: str | None = None
    pending_reviews: dict[str, dict[str, Any]] = {}

    def relation_row(row: Any, source_doc_id: str, target_doc_id: str) -> dict[str, Any]:
        data = dict(row)
        origins_raw = data.pop("origins_json", None)
        edge_json = data.pop("edge_json", None)
        edge_data = json.loads(edge_json) if edge_json else {}
        edge_id = data.get("edge_id") or stable_edge_id(source_doc_id, str(data["relation_type"]), target_doc_id)
        resolution_state = data.pop("resolution_state", None)
        decision = pending_reviews.get(edge_id) if projection_pending else None
        if projection_pending:
            relation_status = str(data.get("status") or "")
            review_state = str((decision or {}).get("review_state") or ("confirmed" if relation_status == "confirmed" else "draft"))
            has_target = conn.execute("SELECT 1 FROM docs_meta WHERE doc_id = ?", (target_doc_id,)).fetchone()
            resolution = "resolved" if has_target else "unresolved"
        else:
            review_state = data.get("review_state") or "draft"
            resolution = resolution_state or data.get("status")
        data["edge_id"] = edge_id
        data["resolution"] = resolution
        data["review_state"] = review_state
        stored_origins = json.loads(origins_raw) if origins_raw else []
        data["origins"] = canonicalize_origins(stored_origins or ([data["origin"]] if projection_pending else []))
        data["status"] = "confirmed" if review_state == "confirmed" else "draft"
        if not projection_pending and not data.get("effective_state"):
            data["effective_state"] = "rejected" if review_state == "rejected" else "active" if resolution == "resolved" else "needs_review"
        if projection_pending:
            data["effective_state"] = "rejected" if review_state == "rejected" else "active" if resolution == "resolved" else "needs_review"
        if decision or edge_data:
            review_data = decision or edge_data
            data["actor"] = review_data.get("actor")
            data["reason"] = review_data.get("reason")
        return {**data, **relation_provenance(canonical_origin(str(data["origin"])))}

    def codegraph_relations(direction: str) -> list[dict[str, Any]]:
        if direction == "out":
            query = """
                SELECT ts.doc_id AS peer_doc_id, e.edge_type, e.target_name,
                       ts.qualified_name AS peer_name, e.source_symbol_id, e.target_symbol_id,
                       ge.edge_id, ge.review_state, ge.effective_state, ge.edge_json
                FROM code_edges e
                JOIN code_symbols ss ON e.source_symbol_id = ss.symbol_id
                JOIN code_symbols ts ON e.target_symbol_id = ts.symbol_id
                LEFT JOIN graph_edges ge ON ge.source_node_id = ('sym:' || e.source_symbol_id)
                  AND ge.target_node_id = ('sym:' || e.target_symbol_id) AND ge.predicate = e.edge_type
                WHERE ss.doc_id = ? AND ts.doc_id != ? AND e.resolution_status = 'resolved'
                ORDER BY ts.doc_id, e.edge_type, e.target_name
            """
        else:
            query = """
                SELECT ss.doc_id AS peer_doc_id, e.edge_type, e.target_name,
                       ss.qualified_name AS peer_name, e.source_symbol_id, e.target_symbol_id,
                       ge.edge_id, ge.review_state, ge.effective_state, ge.edge_json
                FROM code_edges e
                JOIN code_symbols ss ON e.source_symbol_id = ss.symbol_id
                JOIN code_symbols ts ON e.target_symbol_id = ts.symbol_id
                LEFT JOIN graph_edges ge ON ge.source_node_id = ('sym:' || e.source_symbol_id)
                  AND ge.target_node_id = ('sym:' || e.target_symbol_id) AND ge.predicate = e.edge_type
                WHERE ts.doc_id = ? AND ss.doc_id != ? AND e.resolution_status = 'resolved'
                ORDER BY ss.doc_id, e.edge_type, e.target_name
            """
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for row in conn.execute(query, (doc_id, doc_id)).fetchall():
            peer_id = str(row["peer_doc_id"])
            relation_type = str(row["edge_type"])
            edge_id = row["edge_id"] or stable_node_edge_id(
                f"sym:{row['source_symbol_id']}", relation_type, f"sym:{row['target_symbol_id']}"
            )
            decision = pending_reviews.get(edge_id) if projection_pending else None
            edge_data = json.loads(row["edge_json"]) if row["edge_json"] else {}
            review_state = str((decision or {}).get("review_state") or row["review_state"] or "draft")
            if projection_pending:
                effective_state = "rejected" if review_state == "rejected" else "active"
            else:
                effective_state = str(row["effective_state"] or ("rejected" if review_state == "rejected" else "active"))
            key = (peer_id, relation_type)
            group = groups.setdefault(key, {"supports": {}, "names": set(), "reasons": set()})
            group["supports"][edge_id] = (review_state, effective_state)
            group["names"].add(str(row["peer_name"] or row["target_name"] or relation_type))
            reason = (decision or edge_data).get("reason")
            if reason and effective_state == "rejected":
                group["reasons"].add(str(reason))

        results: list[dict[str, Any]] = []
        for (peer_id, relation_type), group in groups.items():
            supports = group["supports"]
            active_supports = {
                edge_id: state for edge_id, state in supports.items() if state[1] != "rejected"
            }
            rejected = not active_supports
            if rejected and not include_rejected:
                continue
            review_state = "rejected" if rejected else "confirmed" if all(
                state[0] == "confirmed" for state in active_supports.values()
            ) else "draft"
            item: dict[str, Any] = {
                "relation_type": relation_type,
                "note": "CodeGraph: " + ", ".join(sorted(group["names"])),
                "status": review_state,
                "review_state": review_state,
                "effective_state": "rejected" if rejected else "active",
                "resolution": "resolved",
                "edge_ids": sorted(supports),
                **relation_provenance("codegraph"),
            }
            if rejected and group["reasons"]:
                item["reason"] = "; ".join(sorted(group["reasons"]))
            item["target_doc_id" if direction == "out" else "source_doc_id"] = peer_id
            results.append(item)
        return results

    if index_db_file(root).is_file():
        conn, _ = _open_doc_index_readonly(root)
        try:
            projection_pending = graph_projection_is_pending(conn)
            if projection_pending:
                with workspace_lock(root):
                    pending_reviews, review_warning = read_edge_reviews(root)
            outgoing = [
                relation_row(r, doc_id, str(r["target_doc_id"]))
                for r in conn.execute(
                    """
                    SELECT r.target_doc_id, r.relation_type, r.note, r.status, r.origin,
                           ge.edge_id, ge.review_state, ge.resolution_state, ge.effective_state, ge.origins_json, ge.edge_json
                    FROM doc_relations r
                    LEFT JOIN graph_edges ge ON ge.source_node_id = ('doc:' || r.source_doc_id)
                        AND ge.target_node_id = ('doc:' || r.target_doc_id) AND ge.predicate = r.relation_type
                    WHERE r.source_doc_id = ?
                    """,
                    (doc_id,),
                ).fetchall()
            ]
            incoming = [
                relation_row(r, str(r["source_doc_id"]), doc_id)
                for r in conn.execute(
                    """
                    SELECT r.source_doc_id, r.target_doc_id, r.relation_type, r.note, r.status, r.origin,
                           ge.edge_id, ge.review_state, ge.resolution_state, ge.effective_state, ge.origins_json, ge.edge_json
                    FROM doc_relations r
                    LEFT JOIN graph_edges ge ON ge.source_node_id = ('doc:' || r.source_doc_id)
                        AND ge.target_node_id = ('doc:' || r.target_doc_id) AND ge.predicate = r.relation_type
                    WHERE r.target_doc_id = ?
                    """,
                    (doc_id,),
                ).fetchall()
            ]
            if not include_rejected:
                outgoing = [row for row in outgoing if row.get("effective_state") != "rejected"]
                incoming = [row for row in incoming if row.get("effective_state") != "rejected"]
            if meta.get("category") == "code":
                seen_out = {(r["target_doc_id"], r["relation_type"]) for r in outgoing}
                for relation in codegraph_relations("out"):
                    key = (relation["target_doc_id"], relation["relation_type"])
                    if key not in seen_out:
                        seen_out.add(key)
                        outgoing.append(relation)
                seen_in = {(r["source_doc_id"], r["relation_type"]) for r in incoming}
                for relation in codegraph_relations("in"):
                    key = (relation["source_doc_id"], relation["relation_type"])
                    if key not in seen_in:
                        seen_in.add(key)
                        incoming.append(relation)
        finally:
            conn.close()

    jobs_conn = open_jobs_db(root)
    try:
        job_rows = jobs_conn.execute(
            "SELECT * FROM extraction_jobs WHERE doc_id = ? ORDER BY submitted_at DESC LIMIT 10",
            (doc_id,),
        ).fetchall()
        recent_jobs = [row_to_job(r) for r in job_rows]
        pending_job = next((j for j in recent_jobs if j["status"] == "pending_merge"), None)
        if pending_job:
            cand_md = _resolve_job_candidate_markdown(root, doc_id=doc_id, job=pending_job, base_md=content)
            if cand_md is not None:
                pending_job["candidate_content"] = cand_md
    finally:
        jobs_conn.close()

    ext_md_path = ddir / "extraction.md"
    ext_json_path = ddir / "extraction.json"
    extraction_md = ext_md_path.read_text(encoding="utf-8") if ext_md_path.is_file() else None
    extraction_data = json.loads(ext_json_path.read_text(encoding="utf-8")) if ext_json_path.is_file() else None

    return {
        "doc_id": doc_id,
        "content": content,
        "extraction_md": extraction_md,
        "extraction": extraction_data,
        "meta": meta,
        "tag_details": _doc_tag_details(root, doc_id, meta),
        "proposed_md": proposed_md,
        "proposed_meta": proposed_meta,
        "pending_extraction_job": pending_job,
        "relations": {"outgoing": outgoing, "incoming": incoming},
        **({"warnings": [review_warning]} if review_warning else {}),
        "allow_draft_unlock": (load_config(root).get("graph") or {}).get("allow_draft_unlock", True) is not False,
        "llm_processing_state": _compute_llm_processing_state(meta, content, doc_dir=ddir),
        "last_applied": (meta.get("extraction") or {}).get("last_applied"),
        "recent_jobs": recent_jobs,
    }


_VALID_RELATION_TYPES = {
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
    "declares",
    "calls",
    "mentions",
}


class DocRelationRequest(BaseModel):
    target_doc_id: str = Field(..., min_length=3)
    relation_type: str = Field(..., min_length=1)
    expected_revision: int
    note: str | None = None
    reason: str | None = None


class KnowledgeEdgeMutation(BaseModel):
    source_doc_id: str | None = Field(default=None, min_length=3)
    target_doc_id: str | None = Field(default=None, min_length=3)
    edge_id: str | None = None
    predicate: str = Field(..., min_length=1)
    expected_revision: int | None = None
    action: str = Field(default="add")  # add | edit | confirm | reject | withdraw
    note: str | None = None
    reason: str | None = None


def _web_actor(request: Request) -> dict[str, str]:
    token = getattr(request.app.state, "auth_token", None)
    if token:
        workspace_id = hashlib.sha256(str(_root(request).resolve()).encode("utf-8")).hexdigest()[:16]
        return {
            "actor_id": f"web-workspace:{workspace_id}",
            "actor_kind": "web_credential",
            "identity_source": "workspace_shared_principal",
        }
    return {
        "actor_id": f"local-account:{getpass.getuser()}",
        "actor_kind": "local_account",
        "identity_source": "operating_system_account",
    }


@router.get("/docs/{doc_id}/relations/suggestions")
def api_suggest_doc_relations(request: Request, doc_id: str, limit: int = 15) -> dict[str, Any]:
    root = _root(request)
    return {"doc_id": doc_id, "suggestions": suggest_doc_relations(root, doc_id, limit=limit)}


@router.post("/knowledge/edges")
def api_mutate_knowledge_edge(request: Request, body: KnowledgeEdgeMutation) -> dict[str, Any]:
    """Apply an editorial action (add, edit, confirm, reject, withdraw) to a graph edge."""
    root = _root(request)
    if body.predicate not in _VALID_RELATION_TYPES and not body.edge_id:
        raise HTTPException(status_code=400, detail={"code": "INVALID_RELATION_TYPE", "message": f"Invalid predicate '{body.predicate}'."})
    if body.action not in {"add", "edit", "confirm", "reject", "withdraw"}:
        raise HTTPException(status_code=400, detail={"code": "INVALID_ACTION", "message": "Action must be add, edit, confirm, reject, or withdraw."})
    if body.note:
        _assert_no_secrets(body.note)
    if body.reason:
        _assert_no_secrets(body.reason)
    with workspace_lock(root, exclusive=True):
        edge_id = body.edge_id
        if not edge_id:
            if not body.source_doc_id or not body.target_doc_id:
                raise HTTPException(status_code=400, detail={"code": "INVALID_RELATION", "message": "Provide an edge_id or both document endpoints."})
            if body.source_doc_id == body.target_doc_id:
                raise HTTPException(status_code=400, detail={"code": "INVALID_RELATION", "message": "Cannot link a document to itself."})
            edge_id = stable_edge_id(body.source_doc_id, body.predicate, body.target_doc_id)

        if body.action in {"add", "confirm", "reject"}:
            # Refuse a damaged review store before either projection or metadata writes.
            load_edge_reviews(root)

        conn, _generation_id = open_index_db(root)
        projection_pending = graph_projection_is_pending(conn)
        conn.close()
        if projection_pending:
            # run_index owns its SQLite connection; never hold one across projection.
            run_index(root, rebuild=False, materialize_drafts=False)
        conn, _generation_id = open_index_db(root)
        try:
            row = conn.execute("SELECT edge_json FROM graph_edges WHERE edge_id = ?", (edge_id,)).fetchone()
            current_edge = json.loads(row["edge_json"]) if row else None
        finally:
            conn.close()
        if body.edge_id and current_edge is None:
            raise HTTPException(status_code=404, detail={"code": "EDGE_NOT_FOUND", "message": "Relationship edge was not found."})
        if body.action in {"edit", "confirm", "reject", "withdraw"} and current_edge is None:
            raise HTTPException(status_code=404, detail={"code": "EDGE_NOT_FOUND", "message": "Relationship edge was not found."})
        source_node_id = str(current_edge["source_node_id"]) if current_edge else f"doc:{body.source_doc_id}"
        target_node_id = str(current_edge["target_node_id"]) if current_edge else f"doc:{body.target_doc_id}"
        if current_edge and current_edge.get("predicate") != body.predicate:
            raise HTTPException(status_code=400, detail={"code": "EDGE_PREDICATE_MISMATCH", "message": "Predicate does not match the selected edge."})
        if body.action in {"add", "edit"} and body.predicate not in _VALID_RELATION_TYPES:
            raise HTTPException(status_code=400, detail={"code": "INVALID_RELATION_TYPE", "message": f"Invalid predicate '{body.predicate}'."})
        source_doc_id = source_node_id.removeprefix("doc:") if source_node_id.startswith("doc:") else None
        target_doc_id = target_node_id.removeprefix("doc:") if target_node_id.startswith("doc:") else None
        source_dir = find_doc_dir(root, source_doc_id) if source_doc_id else None
        target_dir = find_doc_dir(root, target_doc_id) if target_doc_id else None
        if body.action in {"add", "edit"} and (not source_dir or not target_dir):
            raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": "Adding editorial evidence requires two document endpoints."})
        if not current_edge and (not source_dir or not target_dir):
            raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": "Both edge endpoints must exist."})
        if body.action == "confirm" and current_edge and current_edge.get("review_state") == "draft" and (load_config(root).get("graph") or {}).get("allow_draft_unlock", True) is False:
            raise HTTPException(status_code=409, detail={"code": "DRAFT_REVIEW_DISABLED", "message": "Relationship review is disabled in workspace settings."})

        # An edge sourced from a document is versioned by that document, so a stale
        # tab cannot overwrite a newer decision. Edges between non-document nodes
        # (for example symbol-to-symbol `calls`) have no document revision to check.
        revision: int | None = None
        if source_doc_id and source_dir:
            revision = int((json.loads((source_dir / "doc.meta.json").read_text(encoding="utf-8")).get("governance") or {}).get("revision", 1))
            if body.expected_revision is None:
                raise HTTPException(status_code=422, detail={"code": "REVISION_REQUIRED", "message": "expected_revision is required when the edge source is a document."})
            if body.expected_revision != revision:
                raise HTTPException(status_code=409, detail={"code": "REVISION_MISMATCH", "message": "The document changed since it was read.", "current_revision": revision})

        meta_path = source_dir / "doc.meta.json" if source_dir and target_doc_id else None
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path else {}
        relations = list(meta.get("relations") or [])
        previous_relations = json.loads(json.dumps(relations))
        match = next((item for item in relations if item.get("type") == body.predicate and item.get("target_doc_id") == target_doc_id), None)
        if body.action == "withdraw" and target_doc_id:
            relations = [item for item in relations if not (item.get("type") == body.predicate and item.get("target_doc_id") == target_doc_id)]
        elif body.action in {"add", "edit"}:
            if match is None:
                match = {"type": body.predicate, "target_doc_id": target_doc_id, "status": "draft"}
                relations.append(match)
            if body.note is not None:
                match["note"] = body.note
        elif body.action == "confirm" and match is not None:
            match["status"] = "confirmed"

        metadata_changed = bool(meta_path and relations != previous_relations)
        if metadata_changed and meta_path:
            meta["relations"] = relations
            gov = meta.setdefault("governance", {})
            gov["revision"] = int(gov.get("revision", 1)) + 1
            gov["updated_at"] = utc_now_iso()
            _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))

        actor = _web_actor(request)
        if body.action == "confirm":
            save_edge_review(root, edge_id, review_state="confirmed", actor=actor, reason=body.reason)
        elif body.action == "reject":
            save_edge_review(root, edge_id, review_state="rejected", actor=actor, reason=body.reason)
        elif body.action == "add":
            clear_edge_review(root, edge_id)

        run_index(root, doc_id=source_doc_id if metadata_changed else None, rebuild=False, materialize_drafts=False)
        return {"ok": True, "edge_id": edge_id, "revision": revision + 1 if metadata_changed else revision}


@router.post("/docs/{doc_id}/relations")
def api_add_doc_relation(request: Request, doc_id: str, body: DocRelationRequest) -> dict[str, Any]:
    root = _root(request)
    if body.relation_type not in _VALID_RELATION_TYPES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_RELATION_TYPE",
                "message": f"Invalid relation_type '{body.relation_type}'.",
            },
        )
    if body.target_doc_id == doc_id:
        raise HTTPException(status_code=400, detail={"code": "INVALID_RELATION", "message": "Cannot link doc to itself."})
    if not find_doc_dir(root, body.target_doc_id):
        raise HTTPException(
            status_code=404,
            detail={"code": "TARGET_DOC_NOT_FOUND", "message": f"Target doc '{body.target_doc_id}' not found."},
        )

    with workspace_lock(root, exclusive=True):
        ddir = find_doc_dir(root, doc_id)
        if not ddir or not (ddir / "doc.meta.json").is_file():
            raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": f"Document '{doc_id}' not found."})
        meta_path = ddir / "doc.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        current_revision = int((meta.get("governance") or {}).get("revision", 1))
        if body.expected_revision != current_revision:
            raise HTTPException(status_code=409, detail={"code": "REVISION_MISMATCH", "message": "The document changed since it was read.", "current_revision": current_revision})
        if body.note:
            _assert_no_secrets(body.note)
        if body.reason:
            _assert_no_secrets(body.reason)
        rels = list(meta.get("relations") or [])
        existing_rel = next(
            (r for r in rels if r.get("type") == body.relation_type and r.get("target_doc_id") == body.target_doc_id),
            None,
        )
        # The compatibility route can add/update notes, but it cannot unlock a
        # newly created or existing draft relation. Review uses the revisioned
        # knowledge-edge action and its workspace setting gate.
        target_status = str((existing_rel or {}).get("status", "draft"))
        changed = False
        if existing_rel is None:
            entry: dict[str, Any] = {
                "type": body.relation_type,
                "target_doc_id": body.target_doc_id,
                "status": target_status,
            }
            if body.note:
                entry["note"] = body.note
            rels.append(entry)
            meta["relations"] = rels
            changed = True
        else:
            if body.note is not None and existing_rel.get("note") != body.note:
                existing_rel["note"] = body.note
                changed = True

        if changed:
            gov = meta.setdefault("governance", {})
            gov["revision"] = int(gov.get("revision", 1)) + 1
            gov["updated_at"] = utc_now_iso()
            _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))
            run_index(root, doc_id=doc_id, rebuild=False, materialize_drafts=False)
        return {"ok": True, "relations": meta.get("relations") or [], "revision": meta["governance"]["revision"]}


@router.delete("/docs/{doc_id}/relations")
def api_delete_doc_relation(
    request: Request,
    doc_id: str,
    target_doc_id: str = Query(..., min_length=3),
    relation_type: str | None = None,
    expected_revision: int = Query(..., ge=1),
) -> dict[str, Any]:
    root = _root(request)
    with workspace_lock(root, exclusive=True):
        ddir = find_doc_dir(root, doc_id)
        if not ddir or not (ddir / "doc.meta.json").is_file():
            raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": f"Document '{doc_id}' not found."})
        meta_path = ddir / "doc.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        current_revision = int((meta.get("governance") or {}).get("revision", 1))
        if expected_revision != current_revision:
            raise HTTPException(status_code=409, detail={"code": "REVISION_MISMATCH", "message": "The document changed since it was read.", "current_revision": current_revision})
        rels = list(meta.get("relations") or [])
        new_rels = [
            r
            for r in rels
            if not (
                r.get("target_doc_id") == target_doc_id
                and (relation_type is None or r.get("type") == relation_type)
            )
        ]
        if len(new_rels) != len(rels):
            meta["relations"] = new_rels
            gov = meta.setdefault("governance", {})
            gov["revision"] = int(gov.get("revision", 1)) + 1
            gov["updated_at"] = utc_now_iso()
            _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))
            run_index(root, doc_id=doc_id, rebuild=False, materialize_drafts=False)
        return {"ok": True, "relations": meta.get("relations") or [], "revision": meta["governance"]["revision"]}


@router.get("/docs/{doc_id}/codegraph")
def api_get_doc_codegraph(request: Request, doc_id: str) -> dict[str, Any]:
    root = _root(request)
    data, gen_id = get_doc_codegraph(root, doc_id)
    return {"generation_id": gen_id, **data}


@router.get("/docs/{doc_id}/raw")
def api_get_doc_raw(request: Request, doc_id: str, lines: str | None = None) -> dict[str, Any]:
    root = _root(request)
    with workspace_lock(root):
        data, gen_id = fetch_doc(root, doc_id=doc_id, file="raw", lines=lines, include_needs_review=True)
    return {"ok": True, "generation_id": gen_id, **data}


@router.get("/docs/{doc_id}/assets/{asset_path:path}")
def api_get_doc_asset(request: Request, doc_id: str, asset_path: str) -> FileResponse:
    root = _root(request)
    ddir = find_doc_dir(root, doc_id)
    if not ddir:
        raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": f"Document '{doc_id}' not found."})
    assets_root = (ddir / "assets").resolve()
    target = (assets_root / asset_path).resolve()
    if not str(target).startswith(str(assets_root) + os.sep) or not target.is_file():
        raise HTTPException(status_code=404, detail={"code": "ASSET_NOT_FOUND", "message": "Asset not found."})
    return FileResponse(target)


@router.put("/docs/{doc_id}")
def api_update_doc(request: Request, doc_id: str, body: DocUpdateRequest) -> dict[str, Any]:
    root = _root(request)
    with workspace_lock(root, exclusive=True):
        ddir = find_doc_dir(root, doc_id)
        if not ddir or not (ddir / "doc.meta.json").is_file():
            raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": f"Document '{doc_id}' not found."})

        meta_path = ddir / "doc.meta.json"
        md_path = ddir / "doc.md"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        original_meta = json.loads(json.dumps(meta))
        gov = meta.get("governance") or {}
        current_rev = int(gov.get("revision", 1))
        if body.expected_revision != current_rev:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "REVISION_CONFLICT",
                    "message": f"Document revision mismatch: expected {body.expected_revision}, current is {current_rev}.",
                    "current_revision": current_rev,
                },
            )

        current_md = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
        new_md = body.content if body.content is not None else current_md
        if body.content is not None:
            _assert_no_secrets(new_md)
            existing_enh = _extract_extraction_block(current_md)
            if existing_enh and EXTRACTMENT_START not in new_md:
                new_md = new_md.rstrip() + "\n\n" + existing_enh + "\n"

        if body.title is not None:
            meta["title"] = body.title
        if body.category is not None:
            meta["category"] = body.category
        if body.scenario is not None:
            meta["scenario"] = body.scenario
        taxonomy = load_taxonomy(root)
        if body.tags is not None:
            meta["tags"] = _normalize_api_tags(body.tags, taxonomy)
        governance_updates: dict[str, Any] = {}
        if body.owner is not None and gov.get("owner") != body.owner:
            governance_updates["owner"] = body.owner
        if body.lock_human_edits is not None and gov.get("lock_human_edits") != body.lock_human_edits:
            governance_updates["lock_human_edits"] = body.lock_human_edits
        if governance_updates:
            gov = meta.setdefault("governance", {})
            gov.update(governance_updates)

        curated_updates: dict[str, Any] = {}
        if body.curated_notes is not None:
            _assert_no_secrets(body.curated_notes)
            curated_updates["notes"] = body.curated_notes
        if body.extra_tags is not None:
            curated_updates["extra_tags"] = _normalize_api_tags(body.extra_tags, taxonomy)
        if body.excluded_tags is not None:
            curated_updates["excluded_tags"] = _normalize_api_tags(body.excluded_tags, taxonomy)
        if curated_updates:
            curated = meta.get("curated") or {}
            changed_curated = {key: value for key, value in curated_updates.items() if curated.get(key) != value}
            if changed_curated:
                meta.setdefault("curated", {}).update(changed_curated)
        if body.llm_tags is not None:
            normalized_llm = _normalize_api_tags(body.llm_tags, taxonomy)
            if normalized_llm:
                meta["llm_tags"] = normalized_llm
                kept = set(normalized_llm)
                details = [d for d in (meta.get("llm_tag_details") or []) if d.get("tag") in kept]
                if details:
                    meta["llm_tag_details"] = details
                else:
                    meta.pop("llm_tag_details", None)
            else:
                meta.pop("llm_tags", None)
                meta.pop("llm_tag_details", None)

        if body.content is not None and _strip_extraction_block(new_md) != _strip_extraction_block(current_md):
            base_hash = sha256_text(_strip_extraction_block(new_md))
            meta.setdefault("source", {})["content_hash"] = base_hash
            if (meta.get("governance") or gov).get("status") in ("reviewed", "published"):
                meta.setdefault("governance", {}).update({"update_state": "needs_review"})

        if body.status is not None:
            set_review_status(meta, body.status)

        content_changed = new_md != current_md
        meta_changed = meta != original_meta
        if not content_changed and not meta_changed:
            return {
                "ok": True,
                "doc_id": doc_id,
                "revision": current_rev,
                "changed": False,
                "tags": original_meta.get("tags") or [],
                "tag_details": _doc_tag_details(root, doc_id, original_meta),
                "llm_processing_state": _compute_llm_processing_state(original_meta, current_md, doc_dir=ddir),
            }

        new_rev = current_rev + 1
        gov = meta.setdefault("governance", {})
        gov["revision"] = new_rev
        if content_changed:
            meta["sections"] = extract_sections(new_md)
            _atomic_write_text(md_path, new_md)
        _atomic_write_json(meta_path, meta)
        run_index(root, doc_id=doc_id, rebuild=False)

        return {
            "ok": True,
            "doc_id": doc_id,
            "revision": new_rev,
            "changed": True,
            "tags": meta.get("tags") or [],
            "tag_details": _doc_tag_details(root, doc_id, meta),
            "llm_processing_state": _compute_llm_processing_state(meta, new_md, doc_dir=ddir),
        }


@router.post("/docs/{doc_id}/upload")
async def api_upload_doc(request: Request, doc_id: str, file: UploadFile = File(...), force: bool = False) -> dict[str, Any]:
    root = _root(request)
    safe_name = _sanitize_upload_filename(file.filename)
    cfg = load_config(root)
    max_mb = int((cfg.get("web") or {}).get("max_upload_mb", 20))
    max_bytes = max_mb * 1024 * 1024

    content = await file.read()
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail={"code": "FILE_TOO_LARGE", "message": f"File exceeds max upload size ({max_mb} MB)."},
        )

    with workspace_lock(root, exclusive=True):
        uploads = root / "kb" / "sources" / "staging" / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        upload_dir = Path(mkdtemp(dir=uploads))
        target = upload_dir / safe_name
        target.write_bytes(content)
        try:
            res = update_document(root, doc_id=doc_id, new_file=target, force=force)
            return {"ok": True, "filename": safe_name, **res}
        except KBError as exc:
            if exc.code == "HUMAN_LOCK_CONFLICT":
                return {
                    "ok": True,
                    "filename": safe_name,
                    "doc_id": doc_id,
                    "status": "pending_merge",
                    "message": exc.message,
                    **(exc.details or {}),
                }
            if exc.code in ("DOC_NOT_FOUND", "INGEST_FAILED", "UNSUPPORTED_FORMAT", "VALIDATION_FAILED"):
                target.unlink()
                upload_dir.rmdir()
            raise


@router.post("/docs/{doc_id}/merge")
def api_merge_doc(request: Request, doc_id: str, body: DocMergeRequest) -> dict[str, Any]:
    root = _root(request)
    with workspace_lock(root, exclusive=True):
        ddir = find_doc_dir(root, doc_id)
        if not ddir or not (ddir / "doc.meta.json").is_file():
            raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": f"Document '{doc_id}' not found."})

        meta_path = ddir / "doc.meta.json"
        md_path = ddir / "doc.md"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        current_rev = int((meta.get("governance") or {}).get("revision", 1))
        if body.expected_revision != current_rev:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "REVISION_CONFLICT",
                    "message": f"Revision mismatch: expected {body.expected_revision}, current is {current_rev}.",
                    "current_revision": current_rev,
                },
            )

        prop_md_path = ddir / "doc.md.proposed"
        prop_meta_path = ddir / "doc.meta.proposed.json"

        # Job-scoped extraction merge
        if body.job_id:
            if prop_md_path.is_file() or prop_meta_path.is_file():
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "UPSTREAM_PROPOSED_PENDING",
                        "message": "Resolve upstream .proposed changes before merging an Agent extraction candidate.",
                    },
                )
            conn = open_jobs_db(root)
            try:
                row = conn.execute(
                    "SELECT status FROM extraction_jobs WHERE job_id = ? AND doc_id = ?", (body.job_id, doc_id),
                ).fetchone()
            finally:
                conn.close()
            if not row:
                raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job '{body.job_id}' not found for '{doc_id}'."})
            if row["status"] != "pending_merge":
                raise HTTPException(status_code=409, detail={"code": "JOB_NOT_PENDING_MERGE", "message": f"Job '{body.job_id}' is in status '{row['status']}'."})
            rejected = body.action in ("keep_human", "reject_candidate")
            edited_markdown = body.merged_content if body.action == "custom" else None
            try:
                result = merge_extraction_job(
                    root, doc_id=doc_id, job_id=body.job_id, expected_revision=body.expected_revision,
                    reject=rejected, edited_markdown=edited_markdown,
                )
            except KBError as exc:
                if exc.code == "CANDIDATE_NOT_FOUND":
                    raise HTTPException(status_code=404, detail={"code": exc.code, "message": exc.message}) from exc
                if exc.code != "VERSION_CONFLICT":
                    raise
                reason = exc.details.get("reason")
                detail: dict[str, Any] = {"code": exc.code, "message": exc.message, "job_id": body.job_id}
                if reason == "reference_version_mismatch":
                    detail.update(code="REFERENCE_VERSION_CONFLICT", references=exc.details["reference_problems"])
                else:
                    detail["reason"] = reason
                raise HTTPException(status_code=409, detail=detail) from exc
            return {**result, "ok": True, "action": "reject_candidate" if rejected else body.action}

        # Upstream .proposed merge
        if body.action == "custom" and body.merged_content is not None:
            if not prop_md_path.is_file() and not prop_meta_path.is_file():
                raise HTTPException(status_code=400, detail={"code": "NO_PROPOSED_CHANGES", "message": f"No pending .proposed files for '{doc_id}'."})
            _assert_no_secrets(body.merged_content)
            new_rev = current_rev + 1
            proposed_meta = json.loads(prop_meta_path.read_text(encoding="utf-8")) if prop_meta_path.is_file() else dict(meta)
            if "curated" in meta:
                proposed_meta["curated"] = meta["curated"]
            for llm_key in ("llm_tags", "llm_tag_details"):
                if llm_key in meta:
                    proposed_meta[llm_key] = meta[llm_key]
            proposed_meta.setdefault("governance", {})["revision"] = new_rev
            proposed_meta["governance"]["lock_human_edits"] = meta.get("governance", {}).get("lock_human_edits", True)
            if meta.get("governance", {}).get("status") == "published":
                proposed_meta["governance"]["update_state"] = "needs_review"
            proposed_meta["sections"] = extract_sections(body.merged_content)
            _atomic_write_text(md_path, body.merged_content)
            _atomic_write_json(meta_path, proposed_meta)
            if prop_md_path.is_file():
                prop_md_path.unlink()
            if prop_meta_path.is_file():
                prop_meta_path.unlink()
            run_index(root, rebuild=False)
            return {"ok": True, "doc_id": doc_id, "action": "custom", "revision": new_rev}

        res = merge_doc(
            root,
            doc_id=doc_id,
            accept_proposed=(body.action == "accept_proposed"),
            keep_human=(body.action == "keep_human"),
        )
        run_index(root, rebuild=False)
        return {"ok": True, **res}


@router.get("/codegraph")
def api_codegraph(
    request: Request,
    q: str = Query(..., min_length=1),
    mode: str = "symbol",
    repo_id: str | None = None,
    lang: str | None = None,
    depth: int = 2,
    include_needs_review: bool | None = None,
) -> dict[str, Any]:
    root = _root(request)
    data, gen_id = query_codegraph(
        root,
        query=q,
        mode=mode,
        repo_id=repo_id,
        lang=lang,
        depth=depth,
        include_needs_review=include_needs_review,
    )
    return {"generation_id": gen_id, **data}


@router.get("/reports/validation")
def api_validation_report(request: Request, refresh: bool = False) -> dict[str, Any]:
    root = _root(request)
    rep_path = root / "reports" / "validation-report.json"
    if refresh or not rep_path.is_file():
        try:
            validation = validate_docs(root, strict=False)
        except KBError as exc:
            if exc.code == "VALIDATION_FAILED":
                validation = exc.details or {"passed": False, "violations": [], "violation_count": 0}
            else:
                raise
    else:
        validation = json.loads(rep_path.read_text(encoding="utf-8"))

    pending_merge: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    deprecated: list[dict[str, Any]] = []

    docs_root = root / "kb" / "docs"
    if docs_root.is_dir():
        for meta_file in sorted(docs_root.glob("*/*/*/doc.meta.json")):
            ddir = meta_file.parent
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            did = meta.get("doc_id", ddir.name)
            gov = meta.get("governance") or {}
            entry = {
                "doc_id": did,
                "title": meta.get("title", did),
                "category": meta.get("category"),
                "scenario": meta.get("scenario"),
                "revision": gov.get("revision", 1),
                "status": gov.get("status"),
                "update_state": gov.get("update_state"),
                "updated_at": gov.get("updated_at"),
            }
            if (ddir / "doc.md.proposed").is_file() or (ddir / "doc.meta.proposed.json").is_file():
                pending_merge.append({**entry, "merge_kind": "upstream_proposed", "job_id": None})
            if gov.get("update_state") == "needs_review":
                needs_review.append(entry)
            if gov.get("status") == "deprecated":
                deprecated.append(entry)

    jobs_conn = open_jobs_db(root)
    try:
        rows = jobs_conn.execute("SELECT * FROM extraction_jobs WHERE status = 'pending_merge' ORDER BY submitted_at DESC").fetchall()
        for r in rows:
            pending_merge.append(
                {
                    "doc_id": r["doc_id"],
                    "title": r["doc_id"],
                    "revision": r["base_revision"],
                    "merge_kind": "extraction_candidate",
                    "job_id": r["job_id"],
                    "profile_id": r["profile_id"],
                    "updated_at": row_to_job(r)["created_at"],
                }
            )
    finally:
        jobs_conn.close()

    return {
        "validation": validation,
        "pending_merge": pending_merge,
        "needs_review": needs_review,
        "deprecated": deprecated,
    }


@router.post("/governance/run")
def api_governance_run(request: Request, body: GovernanceRunRequest) -> dict[str, Any]:
    root = _root(request)
    if body.stage in ("validate", "index"):
        with workspace_lock(root, exclusive=True):
            if body.stage == "validate":
                try:
                    res = validate_docs(root, doc_id=body.doc_id, strict=False)
                    return {"ok": True, "stage": "validate", "validate": res}
                except KBError as exc:
                    if exc.code == "VALIDATION_FAILED":
                        return {"ok": False, "stage": "validate", "validate": exc.details or {}}
                    raise
            res = run_index(root, rebuild=False)
            return {"ok": True, "stage": "index", "index": res}
    try:
        res = run_pipeline(root, source_id=body.source_id, full=False)
        return {"ok": True, "stage": "all", **res}
    except KBError as exc:
        if exc.code == "HUMAN_LOCK_CONFLICT":
            return {"ok": True, "stage": "all", "warning": exc.message, **(exc.details or {})}
        raise
