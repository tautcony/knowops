"""Document, catalog, search, AST, sync, upload, merge, and validation HTTP APIs."""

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

from kb_cli.core.search.code_ast import get_doc_ast, query_ast, suggest_doc_relations
from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, sha256_text, utc_now_iso
from kb_cli.core.extraction.publication import merge_extraction_job
from kb_cli.core.extraction.validator import render_extraction_section
from kb_cli.core.envelope import KBError
from kb_cli.core.io_utils import (
    atomic_write_json as _atomic_write_json,
    atomic_write_text as _atomic_write_text,
)
from kb_cli.core.db import index_db_file, open_index_db
from kb_cli.core.search.index import _compute_llm_processing_state, run_index
from kb_cli.core.search.knowledge_graph import (
    GRAPH_EDGE_PREDICATES as _VALID_RELATION_TYPES,
    canonical_origin,
    canonicalize_origins,
    clear_edge_review,
    graph_projection_is_pending,
    load_edge_reviews,
    mutate_knowledge_edge,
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
    expand_doc,
    fetch_doc,
    query_docs_meta,
    resolve_tag_params,
    search_docs,
    tag_facets,
)
from kb_cli.core.redact import detect_unredacted_secrets
from kb_cli.core.tags import list_tag_catalog, normalize_llm_tags, validate_tag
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
from kb_cli.core.pipeline.validate import get_validation_report, validate_docs
from kb_cli.core.extraction.queue import extraction_job_dir, open_jobs_db, row_to_job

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
        "llm_tags": [d["tag"] for d in normalize_llm_tags(meta) if d.get("tag")],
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
    from sqlalchemy import select
    from kb_cli.core.models.index import CodeSymbol, DocTag, SymbolTag

    session, _ = open_index_db(root)
    try:
        for row in session.execute(
            select(DocTag.tag, DocTag.origin).where(DocTag.doc_id == doc_id).order_by(DocTag.tag)
        ).mappings().all():
            field = origin_field.get(str(row["origin"]))
            if field and row["tag"] not in details[field]:
                details[field].append(row["tag"])
            if row["tag"] not in details["effective_tags"]:
                details["effective_tags"].append(row["tag"])
        details["symbol_tags"] = [
            r
            for r in session.execute(
                select(SymbolTag.tag)
                .distinct()
                .join(CodeSymbol, CodeSymbol.symbol_id == SymbolTag.symbol_id)
                .where(CodeSymbol.doc_id == doc_id)
                .order_by(SymbolTag.tag)
            )
            .scalars()
            .all()
        ]
    finally:
        session.close()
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
        clean_src = {k: v for k, v in src.items() if k not in ("id", "type")}
        enriched.append(
            {
                **clean_src,
                "source_id": sid,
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

    from kb_cli.core.paths import default_upload_rel_path

    raw_dir = Path(src.get("path") or default_upload_rel_path(root, source_id))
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
    page: int | None = None,
    page_size: int | None = None,
) -> dict[str, Any]:
    root = _root(request)
    taxonomy = load_taxonomy(root)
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
    conn, _ = open_index_db(root, read_only=True, check_rebuild_state=True)
    try:
        rows = query_docs_meta(
            conn,
            categories=[category] if category else None,
            scenarios=[scenario] if scenario else None,
            tags=tag_params["tags"] or None,
            tag_mode=tag_params["tag_mode"],
            exclude_tags=tag_params["exclude_tags"] or None,
            owner=owner,
            status=status,
            update_state=update_state,
            llm_processing_state=llm_processing_state,
            source_id=source_id,
            include_deprecated=bool(status == "deprecated"),
        )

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
    )


def _resolve_job_candidate_markdown(
    root: Path,
    *,
    doc_id: str,
    job: dict[str, Any],
    base_md: str,
) -> str | None:
    sdir = Path(job["snapshot_dir"]) if job.get("snapshot_dir") else extraction_job_dir(root, job["job_id"])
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
    relations_status = "ready"
    review_warning: str | None = None

    def graph_relation_row(row: Any, *, direction: str) -> dict[str, Any]:
        edge_data = json.loads(row["edge_json"])
        origins = canonicalize_origins(edge_data.get("origins") or [])
        primary_origin = "metadata" if "metadata" in origins else (origins[0] if origins else "metadata")
        peer_id = str(row["peer_doc_id"])
        item: dict[str, Any] = {
            "edge_id": str(row["edge_id"]),
            "relation_type": str(row["predicate"]),
            "note": edge_data.get("note"),
            "effective_state": str(row["effective_state"]),
            "resolution": str(row["resolution_state"]),
            "origins": origins,
            "peer_revision": int(row["peer_revision"]) if row["peer_revision"] is not None else None,
            **relation_provenance(primary_origin),
        }
        if edge_data.get("reason"):
            item["reason"] = edge_data.get("reason")
        if direction == "out":
            item["target_doc_id"] = peer_id
        else:
            item["source_doc_id"] = peer_id
            item["source_revision"] = int(row["peer_revision"]) if row["peer_revision"] is not None else None
        return item

    def ast_relations(direction: str) -> list[dict[str, Any]]:
        from sqlalchemy import func, literal, select
        from sqlalchemy.orm import aliased
        from kb_cli.core.models.index import CodeEdge, CodeSymbol, DocsMeta, GraphEdge

        ss = aliased(CodeSymbol)
        ts = aliased(CodeSymbol)
        peer_doc = aliased(DocsMeta)
        if direction == "out":
            stmt = (
                select(
                    ts.doc_id.label("peer_doc_id"),
                    CodeEdge.edge_type,
                    CodeEdge.target_name,
                    ss.qualified_name.label("source_name"),
                    ts.qualified_name.label("peer_name"),
                    CodeEdge.source_symbol_id,
                    CodeEdge.target_symbol_id,
                    GraphEdge.edge_id,
                    GraphEdge.effective_state,
                    GraphEdge.edge_json,
                )
                .join(ss, CodeEdge.source_symbol_id == ss.symbol_id)
                .join(ts, CodeEdge.target_symbol_id == ts.symbol_id)
                .join(peer_doc, ts.doc_id == peer_doc.doc_id)
                .join(
                    GraphEdge,
                    (GraphEdge.source_node_id == func.concat(literal("sym:"), CodeEdge.source_symbol_id))
                    & (GraphEdge.target_node_id == func.concat(literal("sym:"), CodeEdge.target_symbol_id))
                    & (GraphEdge.predicate == CodeEdge.edge_type),
                )
                .where(
                    ss.doc_id == doc_id,
                    ts.doc_id != doc_id,
                    CodeEdge.resolution_status == "resolved",
                    peer_doc.status != "deprecated",
                )
                .order_by(ts.doc_id, CodeEdge.edge_type, CodeEdge.target_name)
            )
        else:
            stmt = (
                select(
                    ss.doc_id.label("peer_doc_id"),
                    CodeEdge.edge_type,
                    CodeEdge.target_name,
                    ss.qualified_name.label("source_name"),
                    ts.qualified_name.label("peer_name"),
                    CodeEdge.source_symbol_id,
                    CodeEdge.target_symbol_id,
                    GraphEdge.edge_id,
                    GraphEdge.effective_state,
                    GraphEdge.edge_json,
                )
                .join(ss, CodeEdge.source_symbol_id == ss.symbol_id)
                .join(ts, CodeEdge.target_symbol_id == ts.symbol_id)
                .join(peer_doc, ss.doc_id == peer_doc.doc_id)
                .join(
                    GraphEdge,
                    (GraphEdge.source_node_id == func.concat(literal("sym:"), CodeEdge.source_symbol_id))
                    & (GraphEdge.target_node_id == func.concat(literal("sym:"), CodeEdge.target_symbol_id))
                    & (GraphEdge.predicate == CodeEdge.edge_type),
                )
                .where(
                    ts.doc_id == doc_id,
                    ss.doc_id != doc_id,
                    CodeEdge.resolution_status == "resolved",
                    peer_doc.status != "deprecated",
                )
                .order_by(ss.doc_id, CodeEdge.edge_type, CodeEdge.target_name)
            )
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for row in conn.execute(stmt).mappings().all():
            peer_id = str(row["peer_doc_id"])
            relation_type = str(row["edge_type"])
            edge_id = str(row["edge_id"])
            edge_data = json.loads(row["edge_json"]) if row["edge_json"] else {}
            effective_state = str(row["effective_state"])
            if effective_state == "rejected" and not include_rejected:
                continue
            key = (peer_id, relation_type)
            group = groups.setdefault(key, {"edges": [], "names": set(), "reasons": set()})
            group["edges"].append(
                {
                    "edge_id": edge_id,
                    "predicate": relation_type,
                    "source_symbol": str(row["source_name"] or row["source_symbol_id"]),
                    "target_symbol": str(row["peer_name"] if direction == "out" else row["target_name"]),
                    "effective_state": effective_state,
                }
            )
            group["names"].add(str(row["peer_name"] or row["target_name"] or relation_type))
            if edge_data.get("reason") and effective_state == "rejected":
                group["reasons"].add(str(edge_data.get("reason")))

        results: list[dict[str, Any]] = []
        for (peer_id, relation_type), group in groups.items():
            edges_list = group["edges"]
            active_edges = [e for e in edges_list if e["effective_state"] != "rejected"]
            rejected = not active_edges
            item: dict[str, Any] = {
                "relation_type": relation_type,
                "note": "AST: " + ", ".join(sorted(group["names"])),
                "effective_state": "rejected" if rejected else "active",
                "resolution": "resolved",
                "edge_ids": sorted(e["edge_id"] for e in edges_list),
                "edges": edges_list,
                **relation_provenance("ast"),
            }
            if rejected and group["reasons"]:
                item["reason"] = "; ".join(sorted(group["reasons"]))
            item["target_doc_id" if direction == "out" else "source_doc_id"] = peer_id
            results.append(item)
        return results

    from kb_cli.core.config import resolve_index_db_url
    from kb_cli.core.db import is_sqlite_url

    if index_db_file(root).is_file() or not is_sqlite_url(resolve_index_db_url(root)):
        conn, _ = _open_doc_index_readonly(root)
        try:
            if graph_projection_is_pending(conn):
                relations_status = "projection_pending"
            else:
                from sqlalchemy import func, select
                from kb_cli.core.models.index import DocsMeta, GraphEdge

                out_stmt = (
                    select(
                        GraphEdge.edge_id,
                        GraphEdge.predicate,
                        GraphEdge.resolution_state,
                        GraphEdge.effective_state,
                        GraphEdge.edge_json,
                        func.substr(GraphEdge.target_node_id, 5).label("peer_doc_id"),
                        DocsMeta.revision.label("peer_revision"),
                    )
                    .join(DocsMeta, func.substr(GraphEdge.target_node_id, 5) == DocsMeta.doc_id)
                    .where(
                        GraphEdge.source_node_id == f"doc:{doc_id}",
                        GraphEdge.target_node_id.like("doc:%"),
                        DocsMeta.status != "deprecated",
                    )
                )
                in_stmt = (
                    select(
                        GraphEdge.edge_id,
                        GraphEdge.predicate,
                        GraphEdge.resolution_state,
                        GraphEdge.effective_state,
                        GraphEdge.edge_json,
                        func.substr(GraphEdge.source_node_id, 5).label("peer_doc_id"),
                        DocsMeta.revision.label("peer_revision"),
                    )
                    .join(DocsMeta, func.substr(GraphEdge.source_node_id, 5) == DocsMeta.doc_id)
                    .where(
                        GraphEdge.target_node_id == f"doc:{doc_id}",
                        GraphEdge.source_node_id.like("doc:%"),
                        DocsMeta.status != "deprecated",
                    )
                )
                if not include_rejected:
                    out_stmt = out_stmt.where(GraphEdge.effective_state != "rejected")
                    in_stmt = in_stmt.where(GraphEdge.effective_state != "rejected")
                outgoing = [
                    graph_relation_row(r, direction="out")
                    for r in conn.execute(out_stmt).mappings().all()
                ]
                incoming = [
                    graph_relation_row(r, direction="in")
                    for r in conn.execute(in_stmt).mappings().all()
                ]
                if meta.get("category") == "code":
                    outgoing = [r for r in outgoing if r.get("origins") != ["ast"]]
                    seen_out = {(r["target_doc_id"], r["relation_type"]) for r in outgoing}
                    for relation in ast_relations("out"):
                        key = (relation["target_doc_id"], relation["relation_type"])
                        if key not in seen_out:
                            seen_out.add(key)
                            outgoing.append(relation)
                    incoming = [r for r in incoming if r.get("origins") != ["ast"]]
                    seen_in = {(r["source_doc_id"], r["relation_type"]) for r in incoming}
                    for relation in ast_relations("in"):
                        key = (relation["source_doc_id"], relation["relation_type"])
                        if key not in seen_in:
                            seen_in.add(key)
                            incoming.append(relation)
        finally:
            conn.close()

    jobs_session = open_jobs_db(root)
    try:
        from sqlalchemy import select
        from kb_cli.core.models.jobs import ExtractionJob

        job_rows = (
            jobs_session.execute(
                select(ExtractionJob)
                .where(ExtractionJob.doc_id == doc_id)
                .order_by(ExtractionJob.submitted_at.desc())
                .limit(10)
            )
            .scalars()
            .all()
        )
        recent_jobs = [row_to_job(r) for r in job_rows]
        pending_job = next((j for j in recent_jobs if j["status"] == "pending_merge"), None)
        if pending_job:
            cand_md = _resolve_job_candidate_markdown(root, doc_id=doc_id, job=pending_job, base_md=content)
            if cand_md is not None:
                pending_job["candidate_content"] = cand_md
    finally:
        jobs_session.close()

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
        "relations_status": relations_status,
        **({"warnings": [review_warning]} if review_warning else {}),
        "llm_processing_state": _compute_llm_processing_state(meta, content, doc_dir=ddir),
        "last_applied": (meta.get("extraction") or {}).get("last_applied"),
        "recent_jobs": recent_jobs,
    }


class KnowledgeEdgeMutation(BaseModel):
    edge_id: str | None = None
    source_doc_id: str | None = Field(default=None, min_length=3)
    target_doc_id: str | None = Field(default=None, min_length=3)
    predicate: str | None = None
    expected_revision: int | None = None
    action: str = Field(default="add")  # add | edit | delete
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
    """Apply an editorial action (add, edit, delete) to a graph edge."""
    root = _root(request)
    if body.note:
        _assert_no_secrets(body.note)
    if body.reason:
        _assert_no_secrets(body.reason)
    return mutate_knowledge_edge(
        root,
        action=body.action,
        edge_id=body.edge_id,
        source_doc_id=body.source_doc_id,
        target_doc_id=body.target_doc_id,
        predicate=body.predicate,
        expected_revision=body.expected_revision,
        note=body.note,
        reason=body.reason,
        actor=_web_actor(request),
    )


@router.get("/docs/{doc_id}/ast")
def api_get_doc_ast(request: Request, doc_id: str) -> dict[str, Any]:
    root = _root(request)
    data, gen_id = get_doc_ast(root, doc_id)
    return {"generation_id": gen_id, **data}


@router.get("/docs/{doc_id}/raw")
def api_get_doc_raw(request: Request, doc_id: str, lines: str | None = None) -> dict[str, Any]:
    root = _root(request)
    with workspace_lock(root):
        data, gen_id = fetch_doc(root, doc_id=doc_id, file="raw", lines=lines)
    return {"ok": True, "generation_id": gen_id, **data}


@router.get("/docs/{doc_id}/fetch")
def api_fetch_doc(
    request: Request,
    doc_id: str,
    file: str = "doc.md",
    section: str | None = None,
    lines: str | None = None,
    with_meta: bool = False,
) -> dict[str, Any]:
    root = _root(request)
    with workspace_lock(root):
        data, gen_id = fetch_doc(
            root,
            doc_id=doc_id,
            file=file,
            section=section or None,
            lines=lines or None,
            with_meta=with_meta,
        )
    return {"ok": True, "generation_id": gen_id, "degraded_sources": compute_degraded_sources(root), **data}


@router.get("/docs/{doc_id}/expand")
def api_expand_doc(
    request: Request,
    doc_id: str,
    depth: int = Query(1, ge=1, le=3),
    direction: str = Query("both", pattern="^(both|out|in)$"),
    include_entity_candidates: bool = False,
    include_rejected: bool = False,
    include_deprecated: bool = False,
) -> dict[str, Any]:
    root = _root(request)
    with workspace_lock(root):
        data, gen_id = expand_doc(
            root,
            doc_id=doc_id,
            depth=depth,
            direction=direction,
            include_entity_candidates=include_entity_candidates,
            include_rejected=include_rejected,
            include_deprecated=include_deprecated,
        )
    return {"ok": True, "generation_id": gen_id, "degraded_sources": compute_degraded_sources(root), **data}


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
    from kb_cli.core.pipeline.doc_edit import update_doc

    root = _root(request)
    res = update_doc(
        root,
        doc_id=doc_id,
        expected_revision=body.expected_revision,
        content=body.content,
        title=body.title,
        category=body.category,
        scenario=body.scenario,
        tags=body.tags,
        owner=body.owner,
        status=body.status,
        curated_notes=body.curated_notes,
        extra_tags=body.extra_tags,
        excluded_tags=body.excluded_tags,
        llm_tags=body.llm_tags,
    )
    meta = res.pop("meta")
    res["tag_details"] = _doc_tag_details(root, doc_id, meta)
    return res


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
        from kb_cli.core.paths import staging_dir as kb_staging_dir

        uploads = kb_staging_dir(root) / "uploads"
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
            from sqlalchemy import select
            from kb_cli.core.models.jobs import ExtractionJob

            session = open_jobs_db(root)
            try:
                job_status = session.execute(
                    select(ExtractionJob.status).where(
                        ExtractionJob.job_id == body.job_id, ExtractionJob.doc_id == doc_id
                    )
                ).scalar_one_or_none()
            finally:
                session.close()
            if job_status is None:
                raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job '{body.job_id}' not found for '{doc_id}'."})
            if job_status != "pending_merge":
                raise HTTPException(status_code=409, detail={"code": "JOB_NOT_PENDING_MERGE", "message": f"Job '{body.job_id}' is in status '{job_status}'."})
            if body.action == "custom":
                raise HTTPException(
                    status_code=400,
                    detail={"code": "UNSUPPORTED_MERGE_ACTION", "message": "Custom markdown merge is not supported for structured extraction jobs."},
                )
            rejected = body.action in ("keep_human", "reject_candidate")
            result = merge_extraction_job(
                root, doc_id=doc_id, job_id=body.job_id, expected_revision=body.expected_revision,
                reject=rejected,
            )
            return {**result, "ok": True, "action": "reject_candidate" if rejected else body.action}

        # Upstream .proposed merge
        res = merge_doc(
            root,
            doc_id=doc_id,
            accept_proposed=(body.action == "accept_proposed"),
            keep_human=(body.action == "keep_human"),
            custom_content=body.merged_content if body.action == "custom" else None,
        )
        return {"ok": True, **res}


@router.get("/ast")
def api_ast(
    request: Request,
    q: str = Query(..., min_length=1),
    mode: str = "symbol",
    repo_id: str | None = None,
    lang: str | None = None,
    depth: int = 2,
) -> dict[str, Any]:
    root = _root(request)
    data, gen_id = query_ast(
        root,
        query=q,
        mode=mode,
        repo_id=repo_id,
        lang=lang,
        depth=depth,
    )
    return {"generation_id": gen_id, **data}


@router.get("/reports/validation")
def api_validation_report(request: Request, refresh: bool = False) -> dict[str, Any]:
    return get_validation_report(_root(request), refresh=refresh)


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
