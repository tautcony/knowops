"""Agent knowledge extraction queue HTTP APIs."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from kb_cli.core.models.jobs import ExtractionJob, JobEvent

from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.envelope import KBError
from kb_cli.core.doc_utils import sha256_text, utc_now_iso
from kb_cli.core.extraction.agent_adapter import SUPPORTED_AGENTS
from kb_cli.core.extraction.profiles import list_extraction_skills
from kb_cli.core.extraction.queue import (
    cancel_job,
    claim_next_job,
    get_latest_worker_heartbeat,
    get_worker_groups_snapshot,
    open_jobs_db,
    record_job_event,
    renew_lease,
    requeue_or_fail_job,
    retry_job,
    row_to_job,
    snapshot_dir,
    submit_extraction_batch,
    update_job_phase,
    update_job_usage,
    upsert_job_event,
    upsert_worker_heartbeat,
)
from kb_cli.core.extraction.references import prepare_job_references
from kb_cli.core.extraction.validator import assert_valid_candidate, load_snapshot_inputs
from kb_cli.core.extraction.publication import apply_validated_candidate, recover_published_extraction
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pricing import calculate_job_cost, load_pricing_state

# Cap what a single claim response can carry: the whole snapshot is serialized as JSON text.
MAX_SNAPSHOT_FILE_BYTES = 2 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BYTES = 16 * 1024 * 1024


class SnapshotTooLargeError(Exception):
    """Raised when a job snapshot exceeds the remote-claim payload budget."""


def _read_snapshot_files(sdir: Path) -> dict[str, str]:
    """Read snapshot text files for a remote worker, enforcing a serialization budget."""
    files: dict[str, str] = {}
    used = 0
    for p in sorted(sdir.rglob("*")):
        if not p.is_file():
            continue
        size = p.stat().st_size
        rel = str(p.relative_to(sdir)).replace("\\", "/")
        if size > MAX_SNAPSHOT_FILE_BYTES:
            raise SnapshotTooLargeError(f"Snapshot file '{rel}' is {size} bytes (limit {MAX_SNAPSHOT_FILE_BYTES}).")
        if used + size > MAX_SNAPSHOT_TOTAL_BYTES:
            raise SnapshotTooLargeError(f"Snapshot exceeds {MAX_SNAPSHOT_TOTAL_BYTES} bytes at '{rel}'.")
        try:
            files[rel] = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        used += size
    return files


router = APIRouter(prefix="/api/extraction", tags=["extraction"])


class ExtractionDocRef(BaseModel):
    doc_id: str
    expected_revision: int


class ExtractionSubmitRequest(BaseModel):
    docs: list[ExtractionDocRef] = Field(min_length=1)
    profile_id: str | None = None
    reference_doc_ids: list[str] = Field(default_factory=list)
    mode: str = Field(default="submit")  # submit | rerun


def _root(request: Request) -> Path:
    return Path(request.app.state.workspace_root)


def _enrich_job_cost(job: dict[str, Any], models_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    cost, cost_source = calculate_job_cost(job.get("model"), job.get("usage"), models_map)
    job["cost"] = cost
    job["cost_source"] = cost_source
    return job


def _list_available_skills(root: Path) -> list[dict[str, Any]]:
    return list_extraction_skills(root)


_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-_]{1,64}$")


class SkillUpsertRequest(BaseModel):
    content: str = Field(..., min_length=1)


@router.get("/skills")
def api_list_skills(request: Request) -> dict[str, Any]:
    root = _root(request)
    return {"skills": list_extraction_skills(root)}


@router.put("/skills/{skill_id}")
def api_upsert_skill(request: Request, skill_id: str, body: SkillUpsertRequest) -> dict[str, Any]:
    if not _SKILL_ID_RE.match(skill_id):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_SKILL_ID", "message": "skill_id must match ^[a-z0-9][a-z0-9-_]{1,64}$."},
        )
    root = _root(request)
    existing = next((s for s in list_extraction_skills(root) if s["skill_id"] == skill_id), None)
    if existing is not None and not existing["editable"]:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SKILL_READONLY",
                "message": f"Inherited skill '{skill_id}' ({existing['origin']}) is read-only and cannot be edited.",
            },
        )
    skill_dir = root / "skills" / "extraction" / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(body.content, encoding="utf-8")
    updated = next((s for s in list_extraction_skills(root) if s["skill_id"] == skill_id), None)
    return {"ok": True, "skill": updated}


@router.delete("/skills/{skill_id}")
def api_delete_skill(request: Request, skill_id: str) -> dict[str, Any]:
    root = _root(request)
    existing = next((s for s in list_extraction_skills(root) if s["skill_id"] == skill_id), None)
    if existing is None:
        raise HTTPException(status_code=404, detail={"code": "SKILL_NOT_FOUND", "message": f"Skill '{skill_id}' not found."})
    if not existing["editable"]:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SKILL_READONLY",
                "message": f"Inherited skill '{skill_id}' ({existing['origin']}) is read-only and cannot be deleted.",
            },
        )
    cfg = load_config(root)
    profiles = (cfg.get("extraction") or {}).get("profiles") or {}
    used_by = [pid for pid, p in profiles.items() if skill_id in (p.get("skills") or [])]
    if used_by:
        raise HTTPException(
            status_code=409,
            detail={"code": "SKILL_IN_USE", "message": f"Skill '{skill_id}' is referenced by profile(s): {', '.join(used_by)}."},
        )
    shutil.rmtree(root / "skills" / "extraction" / skill_id)
    return {"ok": True, "skill_id": skill_id}


def _resolve_profile_id(
    doc_meta: dict[str, Any],
    explicit_profile_id: str | None,
    taxonomy: dict[str, Any],
) -> str | None:
    if explicit_profile_id:
        return explicit_profile_id
    cat = doc_meta.get("category")
    scn = doc_meta.get("scenario")
    scn_cfg = ((taxonomy.get("categories") or {}).get(cat) or {}).get("scenarios", {}).get(scn) or {}
    return scn_cfg.get("extraction_profile")


@router.get("/profiles")
def api_get_profiles(request: Request) -> dict[str, Any]:
    root = _root(request)
    cfg = load_config(root)
    enh = cfg.get("extraction") or {}
    profiles = enh.get("profiles") or {}
    skills = _list_available_skills(root)
    return {
        "max_concurrent_jobs": enh.get("max_concurrent_jobs", 1),
        "profiles": profiles,
        "available_skills": [{"skill_id": s["skill_id"], "path": s["path"]} for s in skills],
        "available_agents": list(SUPPORTED_AGENTS),
    }


@router.get("/workers")
def api_list_workers(request: Request) -> dict[str, Any]:
    root = _root(request)
    conn = open_jobs_db(root)
    try:
        return get_worker_groups_snapshot(conn)
    finally:
        conn.close()


class WorkerHeartbeatBody(BaseModel):
    worker_id: str
    status: str = "idle"
    active_job_id: str | None = None
    meta: dict[str, Any] | None = None


class WorkerClaimBody(BaseModel):
    worker_id: str
    lease_sec: int = 120


class JobLeaseBody(BaseModel):
    worker_id: str
    lease_token: str
    lease_sec: int = 120
    phase: str | None = None
    event: dict[str, Any] | None = None
    upsert_event: bool = False


class JobFinishBody(BaseModel):
    lease_token: str
    ok: bool
    candidate: dict[str, Any] | None = None
    model: str | None = None
    usage: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    transient: bool = False


@router.post("/workers/heartbeat")
def api_worker_heartbeat(request: Request, body: WorkerHeartbeatBody) -> dict[str, Any]:
    root = _root(request)
    meta = dict(body.meta or {})
    if not meta.get("ip") and request.client and request.client.host:
        meta["ip"] = request.client.host
    upsert_worker_heartbeat(
        root,
        body.worker_id,
        status=body.status,
        active_job_id=body.active_job_id,
        meta=meta,
    )
    return {"ok": True}


@router.post("/workers/claim")
def api_worker_claim(request: Request, body: WorkerClaimBody) -> dict[str, Any]:
    root = _root(request)
    job = claim_next_job(root, worker_id=body.worker_id, lease_sec=body.lease_sec)
    if job is None:
        return {"job": None}

    job_id = str(job["job_id"])
    lease_token = str(job["lease_token"])
    upsert_worker_heartbeat(root, body.worker_id, status="active", active_job_id=job_id)
    sdir = snapshot_dir(root, job_id)
    try:
        if job["phase"] == "index" or job["attempt"] > 1:
            with workspace_lock(root, exclusive=True):
                if recover_published_extraction(root, job) is not None:
                    return {"job": None}
        prepare_job_references(root, job=job)
        profile_file = sdir / "profile.json"
        profile_meta = (
            json.loads(profile_file.read_text(encoding="utf-8")) if profile_file.is_file() else {}
        )
        agent_name = str(profile_meta.get("agent") or "acp")
        skill_files = sorted(
            str(p.relative_to(sdir)).replace("\\", "/")
            for p in (sdir / ".agents" / "skills").rglob("SKILL.md")
            if p.is_file()
        )
        snapshot_files: dict[str, str] = _read_snapshot_files(sdir)
        taxonomy = load_taxonomy(root)
        return {
            "job": job,
            "profile": profile_meta,
            "agent": agent_name,
            "skill_files": skill_files,
            "snapshot_files": snapshot_files,
            "taxonomy": taxonomy,
        }
    except SnapshotTooLargeError as exc:
        requeue_or_fail_job(
            root,
            job_id=job_id,
            lease_token=lease_token,
            error_code="SNAPSHOT_TOO_LARGE",
            error_message=str(exc),
            transient=False,
        )
        raise HTTPException(status_code=413, detail={"code": "SNAPSHOT_TOO_LARGE", "message": str(exc)})
    except Exception as exc:
        requeue_or_fail_job(
            root,
            job_id=job_id,
            lease_token=lease_token,
            error_code="CLAIM_PREPARE_ERROR",
            error_message=str(exc),
            transient=False,
        )
        raise HTTPException(status_code=500, detail={"code": "CLAIM_PREPARE_ERROR", "message": str(exc)})


@router.post("/jobs/{job_id}/lease")
def api_job_lease(request: Request, job_id: str, body: JobLeaseBody) -> dict[str, Any]:
    root = _root(request)
    ok = renew_lease(root, job_id=job_id, lease_token=body.lease_token, lease_sec=body.lease_sec)
    if body.phase:
        update_job_phase(root, job_id=job_id, lease_token=body.lease_token, phase=body.phase)
    upsert_worker_heartbeat(root, body.worker_id, status="active", active_job_id=job_id)
    event_id = None
    if body.event:
        ev = body.event
        if body.upsert_event:
            event_id = upsert_job_event(
                root,
                job_id,
                phase=str(ev.get("phase") or body.phase or "agent_exec"),
                event_type=str(ev.get("event_type") or "log"),
                message=str(ev.get("message") or ""),
                payload=ev.get("payload"),
                event_id=ev.get("event_id"),
            )
        else:
            event_id = record_job_event(
                root,
                job_id,
                phase=str(ev.get("phase") or body.phase or "agent_exec"),
                event_type=str(ev.get("event_type") or "log"),
                message=str(ev.get("message") or ""),
                payload=ev.get("payload"),
            )
    return {"ok": ok, "event_id": event_id}


@router.post("/jobs/{job_id}/finish")
def api_job_finish(request: Request, job_id: str, body: JobFinishBody) -> dict[str, Any]:
    root = _root(request)
    if not body.ok:
        new_status = requeue_or_fail_job(
            root,
            job_id=job_id,
            lease_token=body.lease_token,
            error_code=body.error_code or "WORKER_ERROR",
            error_message=body.error_message or "Remote worker failed.",
            transient=body.transient,
        )
        return {"job_id": job_id, "status": new_status, "error_code": body.error_code, "error": body.error_message}

    if body.model or body.usage:
        update_job_usage(root, job_id=job_id, model=body.model, usage=body.usage)

    sdir = snapshot_dir(root, job_id)
    if not sdir.is_dir():
        raise HTTPException(status_code=404, detail={"code": "SNAPSHOT_NOT_FOUND", "message": "Job snapshot missing."})

    session = open_jobs_db(root)
    try:
        row = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one_or_none()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job not found: {job_id}"})
        job = row_to_job(row)
    finally:
        session.close()

    candidate = body.candidate or {}
    update_job_phase(root, job_id=job_id, lease_token=body.lease_token, phase="validate")
    inputs_map = load_snapshot_inputs(sdir)
    taxonomy = load_taxonomy(root)
    assert_valid_candidate(candidate, inputs_map, taxonomy)
    (sdir / "candidate.validated.json").write_text(
        json.dumps(candidate, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    record_job_event(
        root,
        job_id,
        phase="validate",
        event_type="validated",
        message=f"Validated {len(candidate.get('items') or [])} extracted item(s).",
        payload={"items_count": len(candidate.get("items") or [])},
    )
    update_job_phase(root, job_id=job_id, lease_token=body.lease_token, phase="publish")
    if not renew_lease(root, job_id=job_id, lease_token=body.lease_token, lease_sec=120):
        new_status = requeue_or_fail_job(
            root,
            job_id=job_id,
            lease_token=body.lease_token,
            error_code="LEASE_LOST",
            error_message="Worker lost lease before publish.",
            transient=True,
        )
        return {"job_id": job_id, "status": new_status, "error_code": "LEASE_LOST"}

    with workspace_lock(root, exclusive=True):
        res = apply_validated_candidate(
            root,
            doc_id=job["doc_id"],
            job=job,
            candidate=candidate,
            respect_lock=True,
        )
    return {"job_id": job_id, **res}


@router.get("/jobs")
def api_list_jobs(
    request: Request,
    doc_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    root = _root(request)
    session = open_jobs_db(root)
    try:
        count_stmt = select(func.count()).select_from(ExtractionJob)
        stmt = select(ExtractionJob)
        if doc_id:
            count_stmt = count_stmt.where(ExtractionJob.doc_id == doc_id)
            stmt = stmt.where(ExtractionJob.doc_id == doc_id)
        if status:
            count_stmt = count_stmt.where(ExtractionJob.status == status)
            stmt = stmt.where(ExtractionJob.status == status)
        total = int(session.execute(count_stmt).scalar_one())
        rows = (
            session.execute(
                stmt.order_by(ExtractionJob.submitted_at.desc()).limit(limit).offset(offset)
            )
            .scalars()
            .all()
        )
        heartbeat = get_latest_worker_heartbeat(session)
        pricing_models = load_pricing_state(root).get("models") or {}
        return {
            "total": total,
            "jobs": [_enrich_job_cost(row_to_job(r), pricing_models) for r in rows],
            "worker_heartbeat": heartbeat,
        }
    finally:
        session.close()


@router.post("/jobs", status_code=202)
def api_submit_jobs(
    request: Request,
    body: ExtractionSubmitRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    root = _root(request)
    req_hash = sha256_text(body.model_dump_json())
    res = submit_extraction_batch(
        root,
        docs=[{"doc_id": d.doc_id, "expected_revision": d.expected_revision} for d in body.docs],
        profile_id=body.profile_id,
        reference_doc_ids=body.reference_doc_ids,
        mode=body.mode,
        idempotency_key=idempotency_key,
        request_hash=req_hash,
    )
    return JSONResponse(status_code=res["status_code"], content=res["payload"])


@router.get("/jobs/{job_id}")
def api_get_job(request: Request, job_id: str, after_event: int = 0) -> dict[str, Any]:
    root = _root(request)
    session = open_jobs_db(root)
    try:
        row = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one_or_none()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job '{job_id}' not found."})
        pricing_models = load_pricing_state(root).get("models") or {}
        job = _enrich_job_cost(row_to_job(row), pricing_models)
        event_rows = (
            session.execute(
                select(JobEvent)
                .where(JobEvent.job_id == job_id, JobEvent.event_id > after_event)
                .order_by(JobEvent.event_id.asc())
            )
            .scalars()
            .all()
        )
        events = [
            {
                "event_id": r.event_id,
                "job_id": r.job_id,
                "phase": r.phase,
                "event_type": r.event_type,
                "message": r.message,
                "payload": json.loads(r.payload_json or "{}"),
                "created_at": r.created_at,
            }
            for r in event_rows
        ]
        last_event_id = events[-1]["event_id"] if events else after_event

        return {
            "job": job,
            "candidate_content": None,
            "events": events,
            "last_event_id": last_event_id,
        }
    finally:
        session.close()


@router.post("/jobs/{job_id}/retry", status_code=202)
def api_retry_job(request: Request, job_id: str) -> dict[str, Any]:
    return retry_job(_root(request), job_id)


@router.post("/jobs/{job_id}/cancel")
def api_cancel_job(request: Request, job_id: str) -> dict[str, Any]:
    result = cancel_job(_root(request), job_id, reject_terminal=True)
    return {"ok": True, "job_id": job_id, "status": result["status"]}
