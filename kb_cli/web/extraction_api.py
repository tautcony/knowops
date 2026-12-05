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

from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, sha256_text, utc_now_iso
from kb_cli.core.extraction.profiles import list_extraction_skills, resolve_profile, resolve_profile_skills
from kb_cli.core.extraction.queue import (
    _create_job_snapshot,
    claim_next_job,
    record_job_event,
    renew_lease,
    requeue_or_fail_job,
    snapshot_dir,
    update_job_phase,
    update_job_usage,
    upsert_job_event,
    upsert_worker_heartbeat,
)
from kb_cli.core.extraction.references import prepare_job_references
from kb_cli.core.extraction.validator import assert_valid_candidate, load_snapshot_inputs
from kb_cli.core.extraction.worker import apply_validated_candidate
from kb_cli.core.lock import workspace_lock
from kb_cli.core.extraction.state import compute_base_fingerprint, strip_extraction_section
from kb_cli.core.pricing import calculate_job_cost, load_pricing_state
from kb_cli.core.search.index import _compute_llm_processing_state
from kb_cli.web.extraction_store import (
    ACTIVE_JOB_STATUSES,
    append_job_event,
    compute_profile_version,
    extraction_job_dir,
    get_latest_worker_heartbeat,
    get_worker_groups_snapshot,
    new_job_id,
    open_jobs_db,
    row_to_job,
)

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


def _snapshot_job_inputs(
    root: Path,
    *,
    job_id: str,
    ddir: Path,
    meta: dict[str, Any],
    profile_id: str,
    profile: dict[str, Any],
    skills_contents: dict[str, str],
    reference_doc_ids: list[str],
) -> Path:
    jdir = extraction_job_dir(root, job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    md_text = (ddir / "doc.md").read_text(encoding="utf-8") if (ddir / "doc.md").is_file() else ""
    (jdir / "input.md").write_text(md_text, encoding="utf-8")
    (jdir / "input.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (jdir / "profile.json").write_text(
        json.dumps({"profile_id": profile_id, **profile}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if skills_contents:
        sdir = jdir / "skills"
        sdir.mkdir(parents=True, exist_ok=True)
        for sid, scontent in skills_contents.items():
            (sdir / f"{sid}.md").write_text(scontent, encoding="utf-8")
    if reference_doc_ids:
        refs = []
        for rdoc_id in reference_doc_ids:
            rddir = find_doc_dir(root, rdoc_id)
            if rddir and (rddir / "doc.md").is_file():
                refs.append({"doc_id": rdoc_id, "content": (rddir / "doc.md").read_text(encoding="utf-8")})
        (jdir / "references.json").write_text(json.dumps(refs, ensure_ascii=False, indent=2), encoding="utf-8")
    return jdir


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
        "available_agents": ["pi"],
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
        prepare_job_references(root, job=job)
        profile_file = sdir / "profile.json"
        profile_meta = (
            json.loads(profile_file.read_text(encoding="utf-8")) if profile_file.is_file() else {}
        )
        agent_name = str(profile_meta.get("agent") or "pi")
        skill_files = sorted(
            str(p.relative_to(sdir)).replace("\\", "/")
            for p in (sdir / "skills").rglob("SKILL.md")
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

    conn = open_jobs_db(root)
    try:
        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job not found: {job_id}"})
        job = row_to_job(row)
    finally:
        conn.close()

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
    conn = open_jobs_db(root)
    try:
        where: list[str] = []
        params: list[Any] = []
        if doc_id:
            where.append("doc_id = ?")
            params.append(doc_id)
        if status:
            where.append("status = ?")
            params.append(status)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        total = conn.execute(f"SELECT COUNT(*) FROM extraction_jobs{where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM extraction_jobs{where_sql} ORDER BY submitted_at DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        heartbeat = get_latest_worker_heartbeat(conn)
        pricing_models = load_pricing_state(root).get("models") or {}
        return {
            "total": total,
            "jobs": [_enrich_job_cost(row_to_job(r), pricing_models) for r in rows],
            "worker_heartbeat": heartbeat,
        }
    finally:
        conn.close()


@router.post("/jobs", status_code=202)
def api_submit_jobs(
    request: Request,
    body: ExtractionSubmitRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    root = _root(request)
    if body.mode not in ("submit", "rerun"):
        raise HTTPException(status_code=400, detail={"code": "INVALID_MODE", "message": "mode must be 'submit' or 'rerun'."})

    req_hash = sha256_text(body.model_dump_json())
    conn = open_jobs_db(root)
    try:
        if idempotency_key:
            idem_row = conn.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if idem_row:
                if idem_row["request_hash"] != req_hash:
                    raise HTTPException(
                        status_code=409,
                        detail={"code": "IDEMPOTENCY_CONFLICT", "message": "Idempotency-Key reused with different payload."},
                    )
                return JSONResponse(
                    status_code=int(idem_row["status_code"]),
                    content=json.loads(idem_row["response_json"]),
                )

        cfg = load_config(root)
        taxonomy = load_taxonomy(root)
        profiles = (cfg.get("extraction") or {}).get("profiles") or {}
        all_skills = {s["skill_id"]: s["content"] for s in _list_available_skills(root)}

        results: list[dict[str, Any]] = []
        single_doc_mode = len(body.docs) == 1

        for ref in body.docs:
            ddir = find_doc_dir(root, ref.doc_id)
            if not ddir or not (ddir / "doc.meta.json").is_file():
                if single_doc_mode:
                    raise HTTPException(status_code=404, detail={"code": "DOC_NOT_FOUND", "message": f"Document '{ref.doc_id}' not found."})
                results.append({"doc_id": ref.doc_id, "outcome": "not_found", "message": "Document not found."})
                continue

            meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
            current_rev = int((meta.get("governance") or {}).get("revision", 1))
            if ref.expected_revision != current_rev:
                if single_doc_mode:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "REVISION_CONFLICT",
                            "message": f"Revision mismatch for '{ref.doc_id}': expected {ref.expected_revision}, current is {current_rev}.",
                            "current_revision": current_rev,
                        },
                    )
                results.append(
                    {
                        "doc_id": ref.doc_id,
                        "outcome": "revision_conflict",
                        "expected_revision": ref.expected_revision,
                        "current_revision": current_rev,
                    }
                )
                continue

            # Check active job
            ph = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
            active_row = conn.execute(
                f"SELECT * FROM extraction_jobs WHERE doc_id = ? AND status IN ({ph}) LIMIT 1",
                [ref.doc_id, *ACTIVE_JOB_STATUSES],
            ).fetchone()
            if active_row:
                results.append(
                    {
                        "doc_id": ref.doc_id,
                        "outcome": "already_active",
                        "job_id": active_row["job_id"],
                        "status": active_row["status"],
                        "profile_id": active_row["profile_id"],
                    }
                )
                continue

            raw_md = (ddir / "doc.md").read_text(encoding="utf-8") if (ddir / "doc.md").is_file() else ""
            # Check already_current when mode == submit
            llm_state = _compute_llm_processing_state(meta, raw_md, doc_dir=ddir)
            if body.mode == "submit" and llm_state == "current":
                results.append({"doc_id": ref.doc_id, "outcome": "already_current", "llm_processing_state": llm_state})
                continue

            pid = _resolve_profile_id(meta, body.profile_id, taxonomy)
            if not pid:
                results.append({"doc_id": ref.doc_id, "outcome": "no_profile", "message": "No extraction profile configured for this document."})
                continue
            if pid not in profiles:
                if single_doc_mode:
                    raise HTTPException(status_code=400, detail={"code": "PROFILE_NOT_FOUND", "message": f"Extraction profile '{pid}' not found."})
                results.append({"doc_id": ref.doc_id, "outcome": "profile_not_found", "profile_id": pid})
                continue

            profile = profiles[pid]
            skill_ids = resolve_profile_skills(profile.get("skills"))
            skills_contents = {sid: all_skills.get(sid, "") for sid in skill_ids}
            prof_obj = resolve_profile(
                root,
                category=str(meta.get("category") or ""),
                scenario=str(meta.get("scenario") or ""),
                explicit_profile=pid,
            )
            prof_ver = prof_obj.profile_version if prof_obj is not None else compute_profile_version(profile, skills_contents)
            base_md, _ = strip_extraction_section(raw_md)
            base_fp = compute_base_fingerprint(
                category=str(meta.get("category") or ""),
                scenario=str(meta.get("scenario") or ""),
                source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
                base_md=base_md,
            )

            job_id = new_job_id()
            if prof_obj is not None:
                snap_dir = _create_job_snapshot(
                    root,
                    job_id=job_id,
                    doc_id=ref.doc_id,
                    meta=meta,
                    base_md=base_md,
                    ref_doc_ids=body.reference_doc_ids,
                    profile=prof_obj,
                )
            else:
                snap_dir = _snapshot_job_inputs(
                    root,
                    job_id=job_id,
                    ddir=ddir,
                    meta=meta,
                    profile_id=pid,
                    profile=profile,
                    skills_contents=skills_contents,
                    reference_doc_ids=body.reference_doc_ids,
                )
            now = utc_now_iso()
            max_attempts = int(profile.get("max_attempts", 3))
            conn.execute(
                """
                INSERT INTO extraction_jobs (
                    job_id, doc_id, base_revision, base_fingerprint, profile_id, profile_version,
                    mode, status, phase, attempt, max_attempts, available_at, ref_doc_ids_json,
                    snapshot_dir, submitted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', 0, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    ref.doc_id,
                    current_rev,
                    base_fp,
                    pid,
                    prof_ver,
                    body.mode,
                    max_attempts,
                    now,
                    json.dumps(body.reference_doc_ids, ensure_ascii=False),
                    str(snap_dir),
                    now,
                ),
            )
            append_job_event(
                conn,
                job_id,
                phase="queued",
                event_type="submitted",
                message=f"Queued extraction job ({pid}, mode={body.mode}).",
                payload={"profile_id": pid, "profile_version": prof_ver, "base_revision": current_rev},
            )
            results.append(
                {
                    "doc_id": ref.doc_id,
                    "outcome": "queued",
                    "job_id": job_id,
                    "profile_id": pid,
                    "profile_version": prof_ver,
                }
            )

        payload = {"ok": True, "mode": body.mode, "results": results}
        if idempotency_key:
            conn.execute(
                """
                INSERT INTO idempotency_keys (idempotency_key, request_hash, status_code, response_json, created_at)
                VALUES (?, ?, 202, ?, ?)
                """,
                (idempotency_key, req_hash, json.dumps(payload, ensure_ascii=False), utc_now_iso()),
            )
        conn.commit()
        return JSONResponse(status_code=202, content=payload)
    finally:
        conn.close()


@router.get("/jobs/{job_id}")
def api_get_job(request: Request, job_id: str, after_event: int = 0) -> dict[str, Any]:
    root = _root(request)
    conn = open_jobs_db(root)
    try:
        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job '{job_id}' not found."})
        pricing_models = load_pricing_state(root).get("models") or {}
        job = _enrich_job_cost(row_to_job(row), pricing_models)
        event_rows = conn.execute(
            "SELECT * FROM job_events WHERE job_id = ? AND event_id > ? ORDER BY event_id ASC",
            (job_id, after_event),
        ).fetchall()
        events = [
            {
                "event_id": r["event_id"],
                "job_id": r["job_id"],
                "phase": r["phase"],
                "event_type": r["event_type"],
                "message": r["message"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in event_rows
        ]
        last_event_id = events[-1]["event_id"] if events else after_event

        candidate_content = None
        if job.get("candidate_path") and Path(job["candidate_path"]).is_file():
            candidate_content = Path(job["candidate_path"]).read_text(encoding="utf-8")

        return {
            "job": job,
            "candidate_content": candidate_content,
            "events": events,
            "last_event_id": last_event_id,
        }
    finally:
        conn.close()


@router.post("/jobs/{job_id}/retry", status_code=202)
def api_retry_job(request: Request, job_id: str) -> dict[str, Any]:
    root = _root(request)
    conn = open_jobs_db(root)
    try:
        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job '{job_id}' not found."})
        if row["status"] not in ("failed", "cancelled", "superseded"):
            raise HTTPException(
                status_code=409,
                detail={"code": "JOB_NOT_RETRYABLE", "message": f"Cannot retry job in status '{row['status']}'."},
            )
        ph = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
        active = conn.execute(
            f"SELECT job_id FROM extraction_jobs WHERE doc_id = ? AND status IN ({ph}) LIMIT 1",
            [row["doc_id"], *ACTIVE_JOB_STATUSES],
        ).fetchone()
        if active:
            raise HTTPException(
                status_code=409,
                detail={"code": "JOB_ALREADY_ACTIVE", "message": f"Document already has active job '{active['job_id']}'."},
            )

        new_id = new_job_id()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO extraction_jobs (
                job_id, doc_id, base_revision, base_fingerprint, profile_id, profile_version,
                mode, status, phase, attempt, max_attempts, available_at, ref_doc_ids_json,
                snapshot_dir, parent_job_id, submitted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id,
                row["doc_id"],
                row["base_revision"],
                row["base_fingerprint"],
                row["profile_id"],
                row["profile_version"],
                row["mode"],
                row["max_attempts"],
                now,
                row["ref_doc_ids_json"],
                row["snapshot_dir"],
                job_id,
                now,
            ),
        )
        append_job_event(
            conn,
            new_id,
            phase="queued",
            event_type="retried",
            message=f"Retried from job {job_id}.",
            payload={"parent_job_id": job_id},
        )
        conn.commit()
        return {"ok": True, "job_id": new_id, "parent_job_id": job_id, "status": "queued"}
    finally:
        conn.close()


@router.post("/jobs/{job_id}/cancel")
def api_cancel_job(request: Request, job_id: str) -> dict[str, Any]:
    root = _root(request)
    conn = open_jobs_db(root)
    try:
        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": f"Job '{job_id}' not found."})
        if row["status"] in ("succeeded", "cancelled", "failed", "superseded"):
            raise HTTPException(
                status_code=409,
                detail={"code": "JOB_ALREADY_TERMINAL", "message": f"Job '{job_id}' is already '{row['status']}'."},
            )
        conn.execute(
            "UPDATE extraction_jobs SET status = 'cancelled', phase = 'cancelled', finished_at = ? WHERE job_id = ?",
            (utc_now_iso(), job_id),
        )
        append_job_event(conn, job_id, phase="cancelled", event_type="cancelled", message="Job cancelled via Web UI.")
        conn.commit()
        return {"ok": True, "job_id": job_id, "status": "cancelled"}
    finally:
        conn.close()
