"""Persistent extraction job queue in jobs database (SQLite / MySQL)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from kb_cli.core.config import load_config, load_taxonomy, resolve_jobs_db_url
from kb_cli.core.db import ensure_jobs_schema, is_sqlite_url, open_session, upsert_rows
from kb_cli.core.doc_utils import find_doc_dir, read_source_code_for_meta, sha256_text, utc_now_iso
from kb_cli.core.extraction.profiles import resolve_profile, snapshot_profile_to_dir
from kb_cli.core.extraction.references import REFERENCE_MODE_AUTO, REFERENCE_MODE_EXPLICIT
from kb_cli.core.extraction.state import (
    compute_base_fingerprint,
    is_extraction_current_for_profile,
)
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.models.jobs import ExtractionJob, IdempotencyKey, JobEvent, SyncChunkJob, WorkerHeartbeat
from kb_cli.core.redact import redact_text

ACTIVE_JOB_STATUSES = ("queued", "running", "pending_merge")


def jobs_db_path(root: Path) -> Path:
    return root / ".kb-cli" / "jobs.sqlite"


def extraction_snapshots_root(root: Path) -> Path:
    return root / ".kb-cli" / "extract"


def extraction_job_dir(root: Path, job_id: str) -> Path:
    return extraction_snapshots_root(root) / job_id


def new_job_id() -> str:
    return f"enh-{uuid.uuid4().hex[:12]}"


_INIT_LOCK = threading.Lock()


def _connect(root: Path) -> Session:
    url = resolve_jobs_db_url(root)
    if is_sqlite_url(url) and ":memory:" not in url:
        jobs_db_path(root).parent.mkdir(parents=True, exist_ok=True)
    session = open_session(url, read_only=False)
    try:
        with _INIT_LOCK:
            with session.begin():
                ensure_jobs_schema(session)
        return session
    except Exception:
        session.close()
        raise


def open_jobs_db(root: Path) -> Session:
    """Open the extraction jobs DB with its schema/migrations applied.

    Core owns this database, so both the TUI supervisor and the web layer open it through
    here instead of importing each other.
    """
    return _connect(root)


def _iso_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_dict(row: ExtractionJob) -> dict[str, Any]:
    d = {
        "job_id": row.job_id,
        "doc_id": row.doc_id,
        "base_revision": row.base_revision,
        "base_fingerprint": row.base_fingerprint,
        "profile_id": row.profile_id,
        "profile_version": row.profile_version,
        "status": row.status,
        "phase": row.phase,
        "attempt": row.attempt,
        "max_attempts": row.max_attempts,
        "available_at": row.available_at,
        "lease_token": row.lease_token,
        "lease_expires_at": row.lease_expires_at,
        "heartbeat_at": row.heartbeat_at,
        "submitted_at": row.submitted_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "error_code": row.error_code,
        "error_message": row.error_message,
        "snapshot_dir": row.snapshot_dir,
        "idempotency_key": row.idempotency_key,
        "parent_job_id": row.parent_job_id,
        "mode": row.mode,
        "candidate_path": row.candidate_path,
        "model": row.model,
        "ref_doc_ids": json.loads(row.ref_doc_ids_json or "[]"),
        "usage": json.loads(row.usage_json) if row.usage_json else None,
    }
    return d


def record_job_event(
    root: Path,
    job_id: str,
    *,
    phase: str,
    event_type: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> int:
    return upsert_job_event(
        root,
        job_id,
        phase=phase,
        event_type=event_type,
        message=message,
        payload=payload,
        event_id=None,
    )


def upsert_job_event(
    root: Path,
    job_id: str,
    *,
    phase: str,
    event_type: str,
    message: str,
    payload: dict[str, Any] | None = None,
    event_id: int | None = None,
) -> int:
    redacted_msg, _ = redact_text(message)
    payload_str = json.dumps(payload or {}, ensure_ascii=False)
    session = _connect(root)
    try:
        with session.begin():
            if event_id is not None:
                session.execute(
                    update(JobEvent)
                    .where(JobEvent.event_id == event_id)
                    .values(
                        phase=phase,
                        event_type=event_type,
                        message=redacted_msg[:4000],
                        payload_json=payload_str,
                        created_at=utc_now_iso(),
                    )
                )
                return event_id
            ev = JobEvent(
                job_id=job_id,
                phase=phase,
                event_type=event_type,
                message=redacted_msg[:4000],
                payload_json=payload_str,
                created_at=utc_now_iso(),
            )
            session.add(ev)
            session.flush()
            return int(ev.event_id)
    finally:
        session.close()



def upsert_worker_heartbeat(
    root: Path,
    worker_id: str,
    status: str = "idle",
    *,
    active_job_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    session = _connect(root)
    try:
        with session.begin():
            if meta is None and active_job_id is None:
                upsert_rows(
                    session,
                    WorkerHeartbeat,
                    [{"worker_id": worker_id, "last_heartbeat": utc_now_iso(), "status": status}],
                    conflict_cols=["worker_id"],
                    update_cols=["last_heartbeat", "status"],
                )
            else:
                existing = session.execute(
                    select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == worker_id)
                ).scalar_one_or_none()
                merged_meta: dict[str, Any] = {}
                if existing and existing.meta_json:
                    try:
                        merged_meta = json.loads(existing.meta_json) or {}
                    except Exception:
                        merged_meta = {}
                if meta:
                    merged_meta.update(meta)
                next_job_id = active_job_id if status == "active" else None
                upsert_rows(
                    session,
                    WorkerHeartbeat,
                    [
                        {
                            "worker_id": worker_id,
                            "last_heartbeat": utc_now_iso(),
                            "status": status,
                            "active_job_id": next_job_id,
                            "meta_json": json.dumps(merged_meta, ensure_ascii=False),
                        }
                    ],
                    conflict_cols=["worker_id"],
                    update_cols=["last_heartbeat", "status", "active_job_id", "meta_json"],
                )
    finally:
        session.close()


def local_host_slug(host: str | None = None) -> str:
    """Return a short lowercase slug for the current machine hostname."""
    raw = (host or socket.gethostname() or "local").split(".", 1)[0].lower()
    slug = re.sub(r"[^a-z0-9-]+", "-", raw).strip("-")
    return (slug[:16].strip("-")) or "local"


def _is_heartbeat_online(status: str | None, last_heartbeat: str | None, stale_after_sec: int = 45) -> bool:
    if not status or status == "stopped":
        return False
    if not last_heartbeat:
        return True
    try:
        dt = datetime.fromisoformat(str(last_heartbeat).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() <= stale_after_sec
    except ValueError:
        return True


def allocate_stable_group_id_from_groups(
    groups: list[dict[str, Any]],
    *,
    host: str | None = None,
) -> str:
    """Pick a stable host-scoped group_id, reusing an offline one before creating a suffix."""
    slug = local_host_slug(host)
    online_groups = {str(g.get("group_id")) for g in groups if g.get("online")}
    base = f"grp-{slug}"
    if base not in online_groups:
        return base
    idx = 2
    while f"{base}-{idx}" in online_groups:
        idx += 1
    return f"{base}-{idx}"


def allocate_stable_worker_id_from_workers(
    workers: list[dict[str, Any]],
    *,
    host: str | None = None,
    in_use: set[str] | None = None,
) -> str:
    """Pick the lowest offline/unused worker-<host>-<n> ID to reuse prior worker slots."""
    slug = local_host_slug(host)
    busy = {str(w.get("worker_id")) for w in workers if w.get("online")}
    if in_use:
        busy |= set(in_use)
    idx = 1
    while f"worker-{slug}-{idx}" in busy:
        idx += 1
    return f"worker-{slug}-{idx}"


def allocate_stable_ids_local(
    root: Path,
    *,
    host: str | None = None,
    stale_after_sec: int = 45,
) -> tuple[str, str]:
    """Allocate (group_id, worker_id) from local jobs.sqlite, reusing stopped slots."""
    session = _connect(root)
    try:
        rows = session.execute(
            select(
                WorkerHeartbeat.worker_id,
                WorkerHeartbeat.status,
                WorkerHeartbeat.last_heartbeat,
                WorkerHeartbeat.meta_json,
            )
        ).mappings().all()
    finally:
        session.close()

    online_groups: set[str] = set()
    workers: list[dict[str, Any]] = []
    for row in rows:
        online = _is_heartbeat_online(row["status"], row["last_heartbeat"], stale_after_sec=stale_after_sec)
        meta: dict[str, Any] = {}
        if row["meta_json"]:
            try:
                meta = json.loads(row["meta_json"]) or {}
            except Exception:
                meta = {}
        gid = meta.get("group_id")
        if online and gid:
            online_groups.add(str(gid))
        workers.append({"worker_id": str(row["worker_id"]), "online": online})

    gid = allocate_stable_group_id_from_groups(
        [{"group_id": g, "online": True} for g in online_groups],
        host=host,
    )
    wid = allocate_stable_worker_id_from_workers(workers, host=host)
    return gid, wid



def snapshot_dir(root: Path, job_id: str) -> Path:
    """Return the snapshot directory path for a given extraction job."""
    return extraction_snapshots_root(root) / job_id


def _create_job_snapshot(
    root: Path,
    *,
    job_id: str,
    doc_id: str,
    meta: dict[str, Any],
    base_md: str,
    ref_doc_ids: list[str],
    profile: Any,
) -> Path:
    sdir = extraction_snapshots_root(root) / job_id
    inputs_dir = sdir / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)

    redacted_primary, _ = redact_text(base_md)
    (inputs_dir / "primary.md").write_text(redacted_primary, encoding="utf-8")

    manifest: list[dict[str, Any]] = [
        {
            "input_id": "primary",
            "doc_id": doc_id,
            "role": "primary",
            "content_hash": (meta.get("source") or {}).get("content_hash"),
            "revision": (meta.get("governance") or {}).get("revision"),
            "raw_path": (meta.get("source") or {}).get("raw_path"),
            "git": (meta.get("source") or {}).get("git"),
            "file": "inputs/primary.md",
        }
    ]
    if meta.get("category") == "code":
        raw_text, origin = read_source_code_for_meta(root, meta)
        if raw_text is not None:
            redacted_raw, _ = redact_text(raw_text)
            src_meta = meta.get("source") or {}
            git_meta = src_meta.get("git") or {}
            raw_ext = Path(str(git_meta.get("file_path") or src_meta.get("raw_path") or ".txt")).suffix or ".txt"
            raw_fname = f"source_raw{raw_ext}"
            (inputs_dir / raw_fname).write_text(redacted_raw, encoding="utf-8")
            manifest.append(
                {
                    "input_id": "source_raw",
                    "doc_id": doc_id,
                    "role": "source_raw",
                    "raw_path": src_meta.get("raw_path"),
                    "origin": origin,
                    "git": git_meta,
                    "file": f"inputs/{raw_fname}",
                }
            )
    for r_did in ref_doc_ids:
        r_dir = find_doc_dir(root, r_did)
        if not r_dir or not (r_dir / "doc.md").is_file() or not (r_dir / "doc.meta.json").is_file():
            raise KBError(code="REF_DOC_NOT_FOUND", message=f"Reference doc '{r_did}' not found.", exit_code=EXIT_ERROR)
        r_meta = json.loads((r_dir / "doc.meta.json").read_text(encoding="utf-8"))
        r_base = (r_dir / "doc.md").read_text(encoding="utf-8")
        r_redacted, _ = redact_text(r_base)
        input_id = f"ref_{r_did}"
        (inputs_dir / f"{input_id}.md").write_text(r_redacted, encoding="utf-8")
        manifest.append(
            {
                "input_id": input_id,
                "doc_id": r_did,
                "role": "reference",
                "content_hash": (r_meta.get("source") or {}).get("content_hash"),
                "revision": (r_meta.get("governance") or {}).get("revision"),
                "file": f"inputs/{input_id}.md",
                "base_fingerprint": compute_base_fingerprint(
                    category=str(r_meta.get("category") or ""),
                    scenario=str(r_meta.get("scenario") or ""),
                    source_content_hash=str((r_meta.get("source") or {}).get("content_hash") or ""),
                    base_md=r_base,
                ),
                "selection": {"priority": 0, "anchors": [], "reason": "explicit"},
            }
        )

    reference_mode = REFERENCE_MODE_EXPLICIT if ref_doc_ids else REFERENCE_MODE_AUTO
    (inputs_dir / "manifest.json").write_text(
        json.dumps(
            {
                "doc_id": doc_id,
                "reference_mode": reference_mode,
                "references_prepared": reference_mode == REFERENCE_MODE_EXPLICIT,
                "reference_selection": None,
                "inputs": manifest,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    snapshot_profile_to_dir(profile, sdir)
    _snapshot_tag_taxonomy(root, sdir)
    return sdir


def _snapshot_tag_taxonomy(root: Path, sdir: Path) -> None:
    """Expose the controlled tag taxonomy to isolated extraction agents."""
    taxonomy = load_taxonomy(root)
    payload = {
        "tag_taxonomy": taxonomy.get("tag_taxonomy") or {},
        "tag_aliases": taxonomy.get("tag_aliases") or {},
        "tag_presets": taxonomy.get("tag_presets") or {},
    }
    (sdir / "tag_taxonomy.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def submit_job(
    root: Path,
    *,
    doc_id: str,
    profile_id: str | None = None,
    ref_doc_ids: list[str] | None = None,
    rerun: bool = False,
    idempotency_key: str | None = None,
    skip_if_current: bool = False,
) -> dict[str, Any]:
    """Submit a document extraction job, enforcing single active job per doc_id."""
    ddir = find_doc_dir(root, doc_id)
    if not ddir or not (ddir / "doc.meta.json").is_file() or not (ddir / "doc.md").is_file():
        raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)

    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    md_text = (ddir / "doc.md").read_text(encoding="utf-8")
    base_md = md_text

    profile = resolve_profile(
        root,
        category=str(meta.get("category") or ""),
        scenario=str(meta.get("scenario") or ""),
        explicit_profile=profile_id,
    )
    if profile is None:
        return {"doc_id": doc_id, "accepted": False, "reason": "no_profile"}

    if skip_if_current and not rerun and is_extraction_current_for_profile(
        meta, md_text, doc_dir=ddir, profile_id=profile.profile_id, profile_version=profile.profile_version,
    ):
        return {"doc_id": doc_id, "accepted": False, "reason": "already_current"}

    base_rev = int((meta.get("governance") or {}).get("revision", 1))
    base_fp = compute_base_fingerprint(
        category=str(meta.get("category") or ""),
        scenario=str(meta.get("scenario") or ""),
        source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
        base_md=base_md,
    )

    session = _connect(root)
    try:
        if idempotency_key:
            existing_idem = session.execute(
                select(ExtractionJob).where(ExtractionJob.idempotency_key == idempotency_key).limit(1)
            ).scalar_one_or_none()
            if existing_idem:
                d = _row_to_dict(existing_idem)
                d["accepted"] = True
                d["already_active"] = True
                return d

        existing_active = session.execute(
            select(ExtractionJob)
            .where(ExtractionJob.doc_id == doc_id, ExtractionJob.status.in_(ACTIVE_JOB_STATUSES))
            .limit(1)
        ).scalar_one_or_none()
        if existing_active:
            d = _row_to_dict(existing_active)
            d["accepted"] = True
            d["already_active"] = True
            return d

        job_id = f"enh-{uuid.uuid4().hex[:12]}"
        sdir = _create_job_snapshot(
            root,
            job_id=job_id,
            doc_id=doc_id,
            meta=meta,
            base_md=base_md,
            ref_doc_ids=list(ref_doc_ids or []),
            profile=profile,
        )
        now = utc_now_iso()
        if session.in_transaction():
            session.rollback()
        try:
            with session.begin():
                session.add(
                    ExtractionJob(
                        job_id=job_id,
                        doc_id=doc_id,
                        active_doc_id=doc_id,
                        base_revision=base_rev,
                        base_fingerprint=base_fp,
                        profile_id=profile.profile_id,
                        profile_version=profile.profile_version,
                        status="queued",
                        phase="queued",
                        attempt=0,
                        max_attempts=profile.max_attempts,
                        available_at=now,
                        submitted_at=now,
                        snapshot_dir=str(sdir),
                        idempotency_key=idempotency_key,
                        ref_doc_ids_json=json.dumps(list(ref_doc_ids or [])),
                    )
                )
                session.add(
                    JobEvent(
                        job_id=job_id,
                        phase="queued",
                        event_type="submitted",
                        message=f"Submitted job for {doc_id} with profile {profile.profile_id}",
                        created_at=now,
                    )
                )
        except IntegrityError:
            session.rollback()
            existing_active = session.execute(
                select(ExtractionJob)
                .where(ExtractionJob.doc_id == doc_id, ExtractionJob.status.in_(ACTIVE_JOB_STATUSES))
                .limit(1)
            ).scalar_one_or_none()
            if existing_active:
                d = _row_to_dict(existing_active)
                d["accepted"] = True
                d["already_active"] = True
                return d
            raise

        row = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one()
        d = _row_to_dict(row)
        d["accepted"] = True
        d["already_active"] = False
        return d
    finally:
        session.close()


def claim_next_job(
    root: Path,
    *,
    worker_id: str,
    lease_sec: int = 120,
) -> dict[str, Any] | None:
    """Reclaim expired leases and atomically claim the next runnable job."""
    session = _connect(root)
    try:
        now = utc_now_iso()
        with session.begin():
            expired = session.execute(
                select(ExtractionJob).where(
                    ExtractionJob.status == "running",
                    ExtractionJob.lease_expires_at < now,
                )
            ).scalars().all()
            for erow in expired:
                if erow.phase != "index" and int(erow.attempt) >= int(erow.max_attempts):
                    erow.status = "failed"
                    erow.active_doc_id = None
                    erow.phase = "done"
                    erow.finished_at = now
                    erow.lease_token = None
                    erow.lease_expires_at = None
                    erow.error_code = "LEASE_EXPIRED"
                    erow.error_message = "Worker lease expired after max_attempts"
                else:
                    erow.status = "queued"
                    erow.active_doc_id = erow.doc_id
                    if erow.phase != "index":
                        erow.phase = "queued"
                    erow.available_at = now
                    erow.lease_token = None
                    erow.lease_expires_at = None
                    erow.error_code = "LEASE_EXPIRED"
                    erow.error_message = "Lease expired; requeued"

            session.flush()
            stmt = (
                select(ExtractionJob)
                .where(ExtractionJob.status == "queued", ExtractionJob.available_at <= now)
                .order_by(ExtractionJob.available_at.asc(), ExtractionJob.submitted_at.asc())
                .limit(1)
            )
            if session.bind is not None and session.bind.dialect.name != "sqlite":
                stmt = stmt.with_for_update(skip_locked=True)
            row = session.execute(stmt).scalar_one_or_none()
            if not row:
                return None

            job_id = row.job_id
            lease_token = uuid.uuid4().hex
            lease_exp = _iso_after(lease_sec)
            row.status = "running"
            row.active_doc_id = row.doc_id
            if row.phase != "index":
                row.phase = "prepare"
                row.attempt = int(row.attempt) + 1
            row.lease_token = lease_token
            row.lease_expires_at = lease_exp
            row.heartbeat_at = now
            if row.started_at is None:
                row.started_at = now
            session.add(
                JobEvent(
                    job_id=job_id,
                    phase="prepare",
                    event_type="claimed",
                    message=f"Claimed by worker {worker_id}",
                    created_at=now,
                )
            )
        claimed = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one()
        return _row_to_dict(claimed)
    finally:
        session.close()


def renew_lease(root: Path, *, job_id: str, lease_token: str, lease_sec: int = 120) -> bool:
    session = _connect(root)
    try:
        now = utc_now_iso()
        exp = _iso_after(lease_sec)
        with session.begin():
            res = session.execute(
                update(ExtractionJob)
                .where(
                    ExtractionJob.job_id == job_id,
                    ExtractionJob.lease_token == lease_token,
                    ExtractionJob.status == "running",
                )
                .values(lease_expires_at=exp, heartbeat_at=now)
            )
        return cast(CursorResult[Any], res).rowcount == 1
    finally:
        session.close()


def update_job_phase(root: Path, *, job_id: str, lease_token: str, phase: str) -> None:
    session = _connect(root)
    try:
        with session.begin():
            session.execute(
                update(ExtractionJob)
                .where(ExtractionJob.job_id == job_id, ExtractionJob.lease_token == lease_token)
                .values(phase=phase, heartbeat_at=utc_now_iso())
            )
    finally:
        session.close()


def update_job_usage(
    root: Path,
    *,
    job_id: str,
    model: str | None = None,
    usage: dict[str, Any] | None = None,
) -> None:
    """Persist resolved model name and token usage JSON onto extraction_jobs."""
    session = _connect(root)
    try:
        with session.begin():
            session.execute(
                update(ExtractionJob)
                .where(ExtractionJob.job_id == job_id)
                .values(
                    model=model,
                    usage_json=json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                )
            )
    finally:
        session.close()



def requeue_or_fail_job(
    root: Path,
    *,
    job_id: str,
    lease_token: str,
    error_code: str,
    error_message: str,
    transient: bool = True,
    backoff_sec: int = 5,
) -> str:
    """Requeue with backoff if transient and attempts remain, else mark failed. Returns new status."""
    redacted_err, _ = redact_text(error_message)
    session = _connect(root)
    try:
        now = utc_now_iso()
        with session.begin():
            row = session.execute(
                select(ExtractionJob).where(
                    ExtractionJob.job_id == job_id, ExtractionJob.lease_token == lease_token
                )
            ).scalar_one_or_none()
            if not row:
                return "unknown"
            attempt = int(row.attempt)
            max_attempts = int(row.max_attempts)
            if transient and attempt < max_attempts:
                row.status = "queued"
                row.active_doc_id = row.doc_id
                row.phase = "queued"
                row.available_at = _iso_after(backoff_sec * attempt)
                row.lease_token = None
                row.lease_expires_at = None
                row.error_code = error_code
                row.error_message = redacted_err[:500]
                new_status = "queued"
            else:
                row.status = "failed"
                row.active_doc_id = None
                row.phase = "done"
                row.finished_at = now
                row.lease_token = None
                row.lease_expires_at = None
                row.error_code = error_code
                row.error_message = redacted_err[:500]
                new_status = "failed"
            session.add(
                JobEvent(
                    job_id=job_id,
                    phase="done",
                    event_type=new_status,
                    message=f"{error_code}: {redacted_err[:300]}",
                    created_at=now,
                )
            )
        return new_status
    finally:
        session.close()


def defer_job_index_refresh(root: Path, job_id: str, error: str) -> None:
    """Requeue a committed publication for indexing without consuming an Agent attempt."""
    message, _ = redact_text(error)
    session = _connect(root)
    try:
        with session.begin():
            row = session.execute(
                select(ExtractionJob).where(ExtractionJob.job_id == job_id)
            ).scalar_one_or_none()
            if row:
                row.status = "queued"
                row.active_doc_id = row.doc_id
                row.phase = "index"
                row.available_at = _iso_after(5)
                row.finished_at = None
                row.lease_token = None
                row.lease_expires_at = None
                row.error_code = "INDEX_REFRESH_PENDING"
                row.error_message = message[:500]
            session.add(
                JobEvent(
                    job_id=job_id,
                    phase="index",
                    event_type="queued",
                    message=f"Published document; index refresh will retry: {message[:300]}",
                    created_at=utc_now_iso(),
                )
            )
    finally:
        session.close()


def finish_job_status(
    root: Path,
    *,
    job_id: str,
    status: str,
    phase: str = "done",
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    session = _connect(root)
    try:
        now = utc_now_iso()
        is_terminal = status in ("succeeded", "failed", "cancelled", "superseded")
        with session.begin():
            row = session.execute(
                select(ExtractionJob).where(ExtractionJob.job_id == job_id)
            ).scalar_one_or_none()
            if row:
                row.status = status
                row.active_doc_id = None if is_terminal else row.doc_id
                row.phase = phase
                row.finished_at = now if is_terminal else None
                row.lease_token = None
                row.lease_expires_at = None
                row.error_code = error_code
                row.error_message = error_message
    finally:
        session.close()


def list_jobs(
    root: Path,
    *,
    doc_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    session = _connect(root)
    try:
        stmt = select(ExtractionJob)
        if doc_id:
            stmt = stmt.where(ExtractionJob.doc_id == doc_id)
        if status:
            stmt = stmt.where(ExtractionJob.status == status)
        rows = session.execute(stmt.order_by(ExtractionJob.submitted_at.desc()).limit(limit)).scalars().all()
        workers = [
            {
                "worker_id": w.worker_id,
                "last_heartbeat": w.last_heartbeat,
                "status": w.status,
                "active_job_id": w.active_job_id,
                "meta_json": w.meta_json,
            }
            for w in session.execute(
                select(WorkerHeartbeat).order_by(WorkerHeartbeat.last_heartbeat.desc())
            ).scalars().all()
        ]
        return {"jobs": [_row_to_dict(r) for r in rows], "workers": workers}
    finally:
        session.close()


def get_job_status(root: Path, job_id: str, *, after_event: int = 0) -> dict[str, Any]:
    session = _connect(root)
    try:
        row = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one_or_none()
        if not row:
            raise KBError(code="JOB_NOT_FOUND", message=f"Extraction job '{job_id}' not found.", exit_code=EXIT_ERROR)
        events = session.execute(
            select(JobEvent)
            .where(JobEvent.job_id == job_id, JobEvent.event_id > after_event)
            .order_by(JobEvent.event_id.asc())
        ).scalars().all()
        d = _row_to_dict(row)
        d["events"] = [
            {
                "event_id": e.event_id,
                "phase": e.phase,
                "event_type": e.event_type,
                "message": e.message,
                "payload": json.loads(e.payload_json or "{}"),
                "created_at": e.created_at,
            }
            for e in events
        ]
        return d
    finally:
        session.close()


def retry_job(root: Path, job_id: str) -> dict[str, Any]:
    """Retry a failed/cancelled job by creating a new job reusing its snapshot if base_fingerprint matches."""
    session = _connect(root)
    try:
        old = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one_or_none()
        if not old:
            raise KBError(code="JOB_NOT_FOUND", message=f"Extraction job '{job_id}' not found.", exit_code=EXIT_ERROR)
        if old.status not in ("failed", "cancelled"):
            raise KBError(
                code="INVALID_JOB_STATE",
                message=f"Job '{job_id}' has status '{old.status}'; only failed or cancelled jobs can be retried.",
                exit_code=EXIT_MERGE_CONFLICT,
            )
        doc_id = old.doc_id
        active = session.execute(
            select(ExtractionJob.job_id)
            .where(ExtractionJob.doc_id == doc_id, ExtractionJob.status.in_(ACTIVE_JOB_STATUSES))
            .limit(1)
        ).scalar_one_or_none()
        if active:
            raise KBError(
                code="JOB_ALREADY_ACTIVE",
                message=f"Document '{doc_id}' already has active job '{active}'.",
                exit_code=EXIT_MERGE_CONFLICT,
            )
        ddir = find_doc_dir(root, doc_id)
        if not ddir or not (ddir / "doc.meta.json").is_file() or not (ddir / "doc.md").is_file():
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)
        meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
        base_md = (ddir / "doc.md").read_text(encoding="utf-8")
        cur_fp = compute_base_fingerprint(
            category=str(meta.get("category") or ""),
            scenario=str(meta.get("scenario") or ""),
            source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
            base_md=base_md,
        )
        if cur_fp != old.base_fingerprint:
            raise KBError(
                code="VERSION_CONFLICT",
                message=f"Document '{doc_id}' has changed since job '{job_id}' was submitted; use 'extract submit' instead.",
                exit_code=EXIT_MERGE_CONFLICT,
            )

        new_id = new_job_id()
        new_sdir = extraction_job_dir(root, new_id)
        old_sdir = Path(old.snapshot_dir)
        if old_sdir.is_dir():
            shutil.copytree(old_sdir, new_sdir)
        else:
            new_sdir.mkdir(parents=True, exist_ok=True)

        old_mode = old.mode or "submit"
        now = utc_now_iso()
        if session.in_transaction():
            session.rollback()
        with session.begin():
            session.add(
                ExtractionJob(
                    job_id=new_id,
                    doc_id=doc_id,
                    active_doc_id=doc_id,
                    base_revision=int((meta.get("governance") or {}).get("revision", 1)),
                    base_fingerprint=cur_fp,
                    profile_id=old.profile_id,
                    profile_version=old.profile_version,
                    mode=old_mode,
                    status="queued",
                    phase="queued",
                    attempt=0,
                    max_attempts=old.max_attempts,
                    available_at=now,
                    submitted_at=now,
                    snapshot_dir=str(new_sdir),
                    parent_job_id=job_id,
                    ref_doc_ids_json=old.ref_doc_ids_json,
                )
            )
            session.add(
                JobEvent(
                    job_id=new_id,
                    phase="queued",
                    event_type="retried",
                    message=f"Retried from {job_id}",
                    created_at=now,
                )
            )
        row = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == new_id)).scalar_one()
        return {"ok": True, **_row_to_dict(row)}
    finally:
        session.close()


def cancel_job(
    root: Path, job_id: str, *, reject_terminal: bool = False, reject_candidate: bool = False,
) -> dict[str, Any]:
    session = _connect(root)
    try:
        with session.begin():
            row = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one_or_none()
            if not row:
                raise KBError(code="JOB_NOT_FOUND", message=f"Extraction job '{job_id}' not found.", exit_code=EXIT_ERROR)
            if row.status in ("succeeded", "failed", "cancelled", "superseded"):
                if reject_terminal:
                    raise KBError(
                        code="JOB_ALREADY_TERMINAL", message=f"Job '{job_id}' is already '{row.status}'.",
                        exit_code=EXIT_MERGE_CONFLICT,
                    )
                return _row_to_dict(row)
            if row.status != "pending_merge" and row.phase in ("publish", "index"):
                raise KBError(
                    code="JOB_PUBLISH_CONFLICT", message=f"Job '{job_id}' is completing publication.",
                    exit_code=EXIT_MERGE_CONFLICT,
                )
            now = utc_now_iso()
            row.status = "cancelled"
            row.active_doc_id = None
            row.phase = "done"
            row.finished_at = now
            row.lease_token = None
            row.lease_expires_at = None
            session.add(
                JobEvent(
                    job_id=job_id,
                    phase="done",
                    event_type="rejected" if reject_candidate else "cancelled",
                    message="Extraction candidate rejected." if reject_candidate else "Job cancelled.",
                    created_at=now,
                )
            )
        updated = session.execute(select(ExtractionJob).where(ExtractionJob.job_id == job_id)).scalar_one()
        return _row_to_dict(updated)
    finally:
        session.close()


def has_online_local_workers(root: Path, *, stale_after_sec: int = 45) -> bool:
    """Return True if at least one local (127.0.0.1) worker is online."""
    import os

    session = _connect(root)
    try:
        rows = session.execute(
            select(
                WorkerHeartbeat.worker_id,
                WorkerHeartbeat.status,
                WorkerHeartbeat.last_heartbeat,
                WorkerHeartbeat.meta_json,
            )
        ).mappings().all()
    finally:
        session.close()

    for row in rows:
        if not _is_heartbeat_online(row["status"], row["last_heartbeat"], stale_after_sec=stale_after_sec):
            continue
        meta: dict[str, Any] = {}
        if row["meta_json"]:
            try:
                meta = json.loads(row["meta_json"]) or {}
            except Exception:
                meta = {}
        if str(meta.get("ip") or "127.0.0.1") != "127.0.0.1":
            continue
        pid = meta.get("pid")
        if isinstance(pid, int) and pid > 0 and not _is_pid_alive(pid):
            continue
        return True
    return False


def row_to_job(row: Any) -> dict[str, Any]:
    """Convert an extraction_jobs row (ORM or mapping) into the public API dictionary."""
    if isinstance(row, ExtractionJob):
        raw_usage = row.usage_json
        return {
            "job_id": row.job_id,
            "doc_id": row.doc_id,
            "base_revision": row.base_revision,
            "base_fingerprint": row.base_fingerprint,
            "profile_id": row.profile_id,
            "profile_version": row.profile_version,
            "mode": row.mode or "submit",
            "status": row.status,
            "phase": row.phase,
            "attempt": row.attempt,
            "max_attempts": row.max_attempts,
            "reference_doc_ids": json.loads(row.ref_doc_ids_json or "[]"),
            "snapshot_dir": row.snapshot_dir,
            "model": row.model,
            "usage": json.loads(raw_usage) if raw_usage else None,
            "error_code": row.error_code,
            "error_message": row.error_message,
            "parent_job_id": row.parent_job_id,
            "created_at": row.submitted_at,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
            "last_heartbeat_at": row.heartbeat_at,
        }
    keys = set(row.keys())
    raw_usage = row["usage_json"] if "usage_json" in keys else None
    return {
        "job_id": row["job_id"],
        "doc_id": row["doc_id"],
        "base_revision": row["base_revision"],
        "base_fingerprint": row["base_fingerprint"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "mode": row["mode"] if "mode" in keys else "submit",
        "status": row["status"],
        "phase": row["phase"],
        "attempt": row["attempt"],
        "max_attempts": row["max_attempts"],
        "reference_doc_ids": json.loads((row["ref_doc_ids_json"] if "ref_doc_ids_json" in keys else "[]") or "[]"),
        "snapshot_dir": row["snapshot_dir"],
        "model": row["model"] if "model" in keys else None,
        "usage": json.loads(raw_usage) if raw_usage else None,
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "parent_job_id": row["parent_job_id"],
        "created_at": row["submitted_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "last_heartbeat_at": row["heartbeat_at"],
    }


def append_job_event(
    session: Session,
    job_id: str,
    *,
    phase: str,
    event_type: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> int:
    """Insert a job_events row using an existing Session."""
    ev = JobEvent(
        job_id=job_id,
        phase=phase,
        event_type=event_type,
        message=message,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
        created_at=utc_now_iso(),
    )
    session.add(ev)
    session.flush()
    return int(ev.event_id)


def get_latest_worker_heartbeat(session: Session) -> dict[str, Any] | None:
    row = session.execute(
        select(WorkerHeartbeat).order_by(WorkerHeartbeat.last_heartbeat.desc()).limit(1)
    ).scalar_one_or_none()
    if not row:
        return None
    return {
        "worker_id": row.worker_id,
        "status": row.status,
        "active_job_id": row.active_job_id,
        "last_heartbeat_at": row.last_heartbeat,
        "meta": json.loads(row.meta_json or "{}"),
    }


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_pid_alive(pid: int) -> bool:
    """Report whether a PID is running without sending it a signal.

    On Windows ``signal.CTRL_C_EVENT`` is 0, so ``os.kill(pid, 0)`` delivers Ctrl+C to the
    target's console group instead of probing it. That killed the Web UI: its built-in
    worker shares the process, so a health check interrupted the server itself.
    """
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        error_access_denied = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            # Access denied still means "exists"; anything else is a dead PID.
            return ctypes.get_last_error() == error_access_denied
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _is_local_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True
    return _is_pid_alive(pid)


def get_worker_summary(session: Session, stale_after_sec: int = 45) -> dict[str, Any]:
    """Return counts and details of online workers (active/idle) from worker_heartbeats."""
    rows = session.execute(
        select(
            WorkerHeartbeat.worker_id,
            WorkerHeartbeat.status,
            WorkerHeartbeat.last_heartbeat,
            WorkerHeartbeat.meta_json,
        ).order_by(WorkerHeartbeat.last_heartbeat.desc())
    ).mappings().all()
    now = datetime.now(timezone.utc)
    online: list[dict[str, Any]] = []
    for row in rows:
        status = str(row["status"] or "")
        if status == "stopped":
            continue
        hb_dt = _parse_iso_utc(row["last_heartbeat"])
        if hb_dt is not None and (now - hb_dt).total_seconds() > stale_after_sec:
            continue
        meta: dict[str, Any] = {}
        if row["meta_json"]:
            try:
                meta = json.loads(row["meta_json"]) or {}
            except Exception:
                meta = {}
        if str(meta.get("ip") or "127.0.0.1") == "127.0.0.1" and meta.get("pid") and not _is_local_pid_alive(meta.get("pid")):
            continue
        online.append(
            {
                "worker_id": row["worker_id"],
                "status": status,
                "last_heartbeat_at": row["last_heartbeat"],
            }
        )
    active = sum(1 for w in online if w["status"] == "active")
    idle = sum(1 for w in online if w["status"] != "active")
    return {
        "total": len(online),
        "active": active,
        "idle": idle,
        "workers": online,
    }


def get_worker_groups_snapshot(session: Session, stale_after_sec: int = 45) -> dict[str, Any]:
    """Return grouped worker status, active jobs, processed counts, and queue summary."""
    now = datetime.now(timezone.utc)

    queue_counts = {"queued": 0, "running": 0, "pending_merge": 0, "succeeded": 0, "failed": 0}
    for st, cnt in session.execute(
        select(ExtractionJob.status, func.count()).group_by(ExtractionJob.status)
    ).all():
        st_s = str(st)
        if st_s in queue_counts:
            queue_counts[st_s] = int(cnt)
    for st, cnt in session.execute(
        select(SyncChunkJob.status, func.count()).group_by(SyncChunkJob.status)
    ).all():
        st_s = str(st)
        if st_s in queue_counts:
            queue_counts[st_s] += int(cnt)

    running_by_job_id: dict[str, dict[str, Any]] = {}
    for row in session.execute(
        select(
            ExtractionJob.job_id,
            ExtractionJob.doc_id,
            ExtractionJob.profile_id,
            ExtractionJob.status,
            ExtractionJob.phase,
            ExtractionJob.lease_token,
            ExtractionJob.started_at,
            ExtractionJob.heartbeat_at,
        ).where(ExtractionJob.status == "running")
    ).mappings().all():
        item = dict(row)
        running_by_job_id[str(item["job_id"])] = item
    for row in session.execute(
        select(
            SyncChunkJob.chunk_id,
            SyncChunkJob.chunk_index,
            SyncChunkJob.total_chunks,
        ).where(SyncChunkJob.status == "running")
    ).mappings().all():
        cid = str(row["chunk_id"])
        running_by_job_id[cid] = {
            "job_id": cid,
            "doc_id": None,
            "profile_id": None,
            "phase": "index" if cid.startswith("syncidx_") else f"sync {int(row['chunk_index'])}/{int(row['total_chunks'])}",
        }

    hb_rows = session.execute(
        select(
            WorkerHeartbeat.worker_id,
            WorkerHeartbeat.last_heartbeat,
            WorkerHeartbeat.status,
            WorkerHeartbeat.active_job_id,
            WorkerHeartbeat.meta_json,
        ).order_by(WorkerHeartbeat.last_heartbeat.desc())
    ).mappings().all()

    groups_map: dict[str, dict[str, Any]] = {}
    online_workers_total = 0
    active_workers_total = 0
    idle_workers_total = 0
    stopped_workers_total = 0
    online_processed_total = 0

    for row in hb_rows:
        wid = str(row["worker_id"])
        raw_status = str(row["status"] or "idle")
        last_hb = str(row["last_heartbeat"] or "")
        hb_dt = _parse_iso_utc(last_hb)
        is_stale = hb_dt is not None and (now - hb_dt).total_seconds() > stale_after_sec
        is_online = raw_status != "stopped" and not is_stale

        keys = set(row.keys())
        meta: dict[str, Any] = {}
        if "meta_json" in keys and row["meta_json"]:
            try:
                meta = json.loads(row["meta_json"]) or {}
            except Exception:
                meta = {}

        ip_addr = str(meta.get("ip") or "127.0.0.1")
        local_pid_dead = False
        if is_online and ip_addr == "127.0.0.1" and meta.get("pid") and not _is_local_pid_alive(meta.get("pid")):
            is_online = False
            local_pid_dead = True
        host_name = str(meta.get("host") or "")
        worker_mode = str(meta.get("group_type") or "standalone")
        worker_group = str(meta.get("group_id") or "")
        processed_cnt = int(meta.get("processed_count") or 0)
        succeeded_cnt = int(meta.get("succeeded_count") or 0)
        failed_cnt = int(meta.get("failed_count") or 0)

        active_job_id = row["active_job_id"] if "active_job_id" in keys else None
        running_job = running_by_job_id.get(str(active_job_id)) if active_job_id else None

        effective_status = raw_status
        if not is_online:
            effective_status = "stopped" if (raw_status == "stopped" or local_pid_dead) else "stale"
        elif running_job:
            effective_status = "active"
        elif raw_status == "active" and not active_job_id:
            effective_status = "idle"

        if is_online:
            online_workers_total += 1
            online_processed_total += processed_cnt
            if effective_status == "active":
                active_workers_total += 1
            else:
                idle_workers_total += 1
        else:
            stopped_workers_total += 1

        worker_entry = {
            "worker_id": wid,
            "pid": meta.get("pid"),
            "host": host_name or None,
            "ip": ip_addr,
            "mode": worker_mode,
            "group_id": worker_group or None,
            "status": effective_status,
            "online": is_online,
            "active_job_id": (running_job or {}).get("job_id") or active_job_id,
            "active_doc_id": (running_job or {}).get("doc_id"),
            "active_profile_id": (running_job or {}).get("profile_id"),
            "active_phase": (running_job or {}).get("phase"),
            "processed_count": processed_cnt,
            "succeeded_count": succeeded_cnt,
            "failed_count": failed_cnt,
            "started_at": meta.get("started_at"),
            "last_heartbeat_at": last_hb,
        }

        group_key = worker_group or ip_addr
        grp = groups_map.setdefault(
            group_key,
            {
                "group_id": group_key,
                "ip": ip_addr,
                "hosts": [],
                "group_type": worker_mode if worker_group else "ip",
                "online": False,
                "total": 0,
                "online_count": 0,
                "active": 0,
                "idle": 0,
                "stopped": 0,
                "processed_count": 0,
                "succeeded_count": 0,
                "failed_count": 0,
                "started_at": meta.get("started_at"),
                "last_heartbeat_at": last_hb,
                "workers": [],
            },
        )
        if host_name and host_name not in grp["hosts"]:
            grp["hosts"].append(host_name)
        grp["total"] += 1
        grp["processed_count"] += processed_cnt
        grp["succeeded_count"] += succeeded_cnt
        grp["failed_count"] += failed_cnt
        if last_hb and (not grp["last_heartbeat_at"] or last_hb > grp["last_heartbeat_at"]):
            grp["last_heartbeat_at"] = last_hb
        if meta.get("started_at") and (not grp["started_at"] or str(meta["started_at"]) < str(grp["started_at"])):
            grp["started_at"] = meta["started_at"]
        if is_online:
            grp["online"] = True
            grp["online_count"] += 1
            if effective_status == "active":
                grp["active"] += 1
            else:
                grp["idle"] += 1
        else:
            grp["stopped"] += 1
        grp["workers"].append(worker_entry)

    for grp in groups_map.values():
        grp["workers"].sort(key=lambda w: (0 if w["online"] else 1, w["worker_id"]))

    groups = sorted(
        groups_map.values(),
        key=lambda g: (0 if g["online"] else 1, -(1 if g["last_heartbeat_at"] else 0), g["last_heartbeat_at"] or ""),
    )

    online_groups_count = sum(1 for g in groups if g["online"])
    return {
        "summary": {
            "online_groups": online_groups_count,
            "total_groups": len(groups),
            "online_workers": online_workers_total,
            "active_workers": active_workers_total,
            "idle_workers": idle_workers_total,
            "stopped_workers": stopped_workers_total,
            "total_processed_by_online": online_processed_total,
            "queue": queue_counts,
        },
        "groups": groups,
    }


def submit_extraction_batch(
    root: Path,
    *,
    docs: list[dict[str, Any]],
    profile_id: str | None = None,
    reference_doc_ids: list[str] | None = None,
    mode: str = "submit",
    idempotency_key: str | None = None,
    request_hash: str | None = None,
) -> dict[str, Any]:
    """Batch-submit extraction jobs with expected_revision, idempotency, and active-job guards."""
    if mode not in ("submit", "rerun"):
        raise KBError(code="INVALID_MODE", message="mode must be 'submit' or 'rerun'.", exit_code=EXIT_ERROR)

    ref_ids = list(reference_doc_ids or [])
    session = _connect(root)
    try:
        if idempotency_key:
            idem_row = session.execute(
                select(IdempotencyKey).where(IdempotencyKey.idempotency_key == idempotency_key)
            ).scalar_one_or_none()
            if idem_row:
                if request_hash is not None and idem_row.request_hash != request_hash:
                    raise KBError(
                        code="IDEMPOTENCY_CONFLICT",
                        message="Idempotency-Key reused with different payload.",
                        exit_code=EXIT_MERGE_CONFLICT,
                    )
                return {
                    "status_code": int(idem_row.status_code),
                    "payload": json.loads(idem_row.response_json),
                }

        cfg = load_config(root)
        taxonomy = load_taxonomy(root)
        profiles = (cfg.get("extraction") or {}).get("profiles") or {}

        results: list[dict[str, Any]] = []
        single_doc_mode = len(docs) == 1

        for ref in docs:
            doc_id = str(ref.get("doc_id") or "")
            expected_rev = int(ref["expected_revision"])
            ddir = find_doc_dir(root, doc_id)
            if not ddir or not (ddir / "doc.meta.json").is_file():
                if single_doc_mode:
                    raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)
                results.append({"doc_id": doc_id, "outcome": "not_found", "message": "Document not found."})
                continue

            meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
            current_rev = int((meta.get("governance") or {}).get("revision", 1))
            if expected_rev != current_rev:
                if single_doc_mode:
                    raise KBError(
                        code="REVISION_CONFLICT",
                        message=f"Revision mismatch for '{doc_id}': expected {expected_rev}, current is {current_rev}.",
                        exit_code=EXIT_MERGE_CONFLICT,
                        details={"current_revision": current_rev},
                    )
                results.append(
                    {
                        "doc_id": doc_id,
                        "outcome": "revision_conflict",
                        "expected_revision": expected_rev,
                        "current_revision": current_rev,
                    }
                )
                continue

            active_row = session.execute(
                select(ExtractionJob)
                .where(ExtractionJob.doc_id == doc_id, ExtractionJob.status.in_(ACTIVE_JOB_STATUSES))
                .limit(1)
            ).scalar_one_or_none()
            if active_row:
                results.append(
                    {
                        "doc_id": doc_id,
                        "outcome": "already_active",
                        "job_id": active_row.job_id,
                        "status": active_row.status,
                        "profile_id": active_row.profile_id,
                    }
                )
                continue

            raw_md = (ddir / "doc.md").read_text(encoding="utf-8") if (ddir / "doc.md").is_file() else ""
            cat = str(meta.get("category") or "")
            scn = str(meta.get("scenario") or "")
            pid = profile_id or (((taxonomy.get("categories") or {}).get(cat) or {}).get("scenarios", {}).get(scn) or {}).get("extraction_profile")
            if not pid:
                results.append({"doc_id": doc_id, "outcome": "no_profile", "message": "No extraction profile configured for this document."})
                continue
            if pid not in profiles:
                if single_doc_mode:
                    raise KBError(code="PROFILE_NOT_FOUND", message=f"Extraction profile '{pid}' not found.", exit_code=EXIT_ERROR)
                results.append({"doc_id": doc_id, "outcome": "profile_not_found", "profile_id": pid})
                continue

            profile = resolve_profile(root, category=cat, scenario=scn, explicit_profile=pid)
            if profile is None:
                results.append({"doc_id": doc_id, "outcome": "no_profile"})
                continue
            prof_ver = profile.profile_version
            if mode == "submit" and is_extraction_current_for_profile(
                meta, raw_md, doc_dir=ddir, profile_id=pid, profile_version=prof_ver,
            ):
                results.append({"doc_id": doc_id, "outcome": "already_current", "llm_processing_state": "current"})
                continue

            base_fp = compute_base_fingerprint(
                category=cat,
                scenario=scn,
                source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
                base_md=raw_md,
            )

            job_id = new_job_id()
            snap_dir = _create_job_snapshot(
                root,
                job_id=job_id,
                doc_id=doc_id,
                meta=meta,
                base_md=raw_md,
                ref_doc_ids=ref_ids,
                profile=profile,
            )
            now = utc_now_iso()
            if session.in_transaction():
                session.rollback()
            with session.begin():
                session.add(
                    ExtractionJob(
                        job_id=job_id,
                        doc_id=doc_id,
                        active_doc_id=doc_id,
                        base_revision=current_rev,
                        base_fingerprint=base_fp,
                        profile_id=pid,
                        profile_version=prof_ver,
                        mode=mode,
                        status="queued",
                        phase="queued",
                        attempt=0,
                        max_attempts=profile.max_attempts,
                        available_at=now,
                        ref_doc_ids_json=json.dumps(ref_ids, ensure_ascii=False),
                        snapshot_dir=str(snap_dir),
                        submitted_at=now,
                    )
                )
                append_job_event(
                    session,
                    job_id,
                    phase="queued",
                    event_type="submitted",
                    message=f"Queued extraction job ({pid}, mode={mode}).",
                    payload={"profile_id": pid, "profile_version": prof_ver, "base_revision": current_rev},
                )
            results.append(
                {
                    "doc_id": doc_id,
                    "outcome": "queued",
                    "job_id": job_id,
                    "profile_id": pid,
                    "profile_version": prof_ver,
                }
            )

        payload = {"ok": True, "mode": mode, "results": results}
        if idempotency_key:
            if session.in_transaction():
                session.rollback()
            with session.begin():
                session.add(
                    IdempotencyKey(
                        idempotency_key=idempotency_key,
                        request_hash=request_hash or "",
                        status_code=202,
                        response_json=json.dumps(payload, ensure_ascii=False),
                        created_at=utc_now_iso(),
                    )
                )
        return {"status_code": 202, "payload": payload}
    finally:
        session.close()

