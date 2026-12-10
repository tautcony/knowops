"""Persistent parent sync jobs and sync_chunk_jobs in jobs database (SQLite / MySQL)."""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from kb_cli.core.db import chunked, insert_ignore_rows
from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.extraction.queue import open_jobs_db
from kb_cli.core.models.jobs import SyncChunkJob, SyncJob

_MAX_FINISHED_JOBS = 50
_ACTIVE_STATUSES = ("queued", "running")


def _legacy_jobs_path(root: Path) -> Path:
    from kb_cli.core.paths import sync_jobs_path

    return sync_jobs_path(root)


def _legacy_lock_dir(root: Path) -> Path:
    return root / ".kb-cli" / "sync-jobs"


def _cleanup_legacy_sync_artifacts(root: Path) -> None:
    legacy_file = _legacy_jobs_path(root)
    if legacy_file.is_file():
        legacy_file.unlink()
    lock_dir = _legacy_lock_dir(root)
    if lock_dir.is_dir():
        shutil.rmtree(lock_dir, ignore_errors=True)
    lock_file = root / ".kb-cli" / "sync-jobs.lock"
    if lock_file.is_file():
        lock_file.unlink()


def import_legacy_sync_jobs(root: Path) -> int:
    """One-time import of legacy kb/sources/sync-jobs.json into jobs database."""
    legacy_file = _legacy_jobs_path(root)
    if not legacy_file.is_file():
        _cleanup_legacy_sync_artifacts(root)
        return 0

    try:
        raw = json.loads(legacy_file.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("sync-jobs.json is not a JSON list")
    except Exception as exc:
        logging.getLogger(__name__).warning("Unreadable legacy sync-jobs.json ignored: %s", exc)
        _cleanup_legacy_sync_artifacts(root)
        return 0

    now = utc_now_iso()
    rows: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("job_id"):
            continue
        job_id = str(item["job_id"])
        status = str(item.get("status") or "failed")
        progress = int(item.get("progress") or 0)
        stage = str(item.get("current_stage") or status)
        error = item.get("error")
        finished_at = item.get("finished_at")
        events = list(item.get("events") or [])
        if status in _ACTIVE_STATUSES:
            status = "failed"
            stage = "failed"
            progress = 100
            error = error or "Legacy sync job interrupted before SQLite migration."
            finished_at = finished_at or now
            events.append(
                {
                    "seq": len(events) + 1,
                    "stage": "failed",
                    "progress": 100,
                    "message": error,
                    "created_at": now,
                }
            )
        result = item.get("result")
        rows.append(
            {
                "job_id": job_id,
                "source_id": str(item.get("source_id") or ""),
                "full": 1 if item.get("full") else 0,
                "status": status,
                "progress": progress,
                "current_stage": stage,
                "created_at": str(item.get("created_at") or now),
                "started_at": item.get("started_at"),
                "finished_at": finished_at,
                "error": error,
                "warning": item.get("warning"),
                "events_json": json.dumps(events, ensure_ascii=False),
                "result_json": json.dumps(result, ensure_ascii=False) if result is not None else None,
            }
        )

    session = open_jobs_db(root)
    try:
        with session.begin():
            insert_ignore_rows(session, SyncJob, rows, conflict_cols=["job_id"])
    finally:
        session.close()

    _cleanup_legacy_sync_artifacts(root)
    return len(rows)


def _open_sync_db(root: Path) -> Session:
    import_legacy_sync_jobs(root)
    return open_jobs_db(root)


def extract_job_counts(job: dict[str, Any]) -> dict[str, int] | None:
    result = job.get("result")
    if not isinstance(result, dict):
        return None
    ingest = result.get("ingest") or {}
    meta = result.get("meta") or {}
    sync = result.get("sync") or {}
    parsed = len(ingest.get("doc_ids") or ingest.get("ingested") or [])
    failed = len(ingest.get("failed") or [])
    succeeded = len(meta.get("updated") or [])
    pending_merge = len(meta.get("proposed") or result.get("pending_merge") or [])
    return {
        "processed_count": max(parsed, succeeded + pending_merge) + failed,
        "succeeded_count": succeeded,
        "failed_count": failed,
        "pending_merge_count": pending_merge,
        "unsupported_count": len(sync.get("unsupported") or []) or int(sync.get("unsupported_count") or 0),
        "skipped_file_count": sum(report.get("skipped", 0) for report in sync.get("sources") or []),
        "skipped_unit_count": ingest.get("skipped_units", 0),
        "validation_error_count": (result.get("validate") or {}).get("violation_count", 0),
        "deprecated_count": meta.get("deprecated", 0),
    }


def _row_to_sync_job(row: SyncJob) -> dict[str, Any]:
    result = json.loads(row.result_json) if row.result_json else None
    job = {
        "job_id": row.job_id,
        "source_id": row.source_id,
        "full": bool(row.full),
        "status": row.status,
        "progress": int(row.progress),
        "current_stage": row.current_stage,
        "created_at": row.created_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "error": row.error,
        "warning": row.warning,
        "events": json.loads(row.events_json or "[]"),
        "result": result,
    }
    job["counts"] = extract_job_counts(job)
    return job


def _prune_finished_jobs_in_tx(session: Session) -> None:
    finished_ids = (
        session.execute(
            select(SyncJob.job_id)
            .where(SyncJob.status.not_in(["queued", "running"]))
            .order_by(SyncJob.created_at.desc())
        )
        .scalars()
        .all()
    )
    to_delete = finished_ids[_MAX_FINISHED_JOBS:]
    for batch in chunked(to_delete):
        session.execute(delete(SyncJob).where(SyncJob.job_id.in_(batch)))


def create_sync_job(root: Path, *, source_id: str, full: bool = False) -> dict[str, Any]:
    now = utc_now_iso()
    job_id = f"sync_{uuid.uuid4().hex[:12]}"
    events = [
        {
            "seq": 1,
            "stage": "queued",
            "progress": 0,
            "message": f"已提交数据源 {source_id} {'全量重扫' if full else '增量同步'}任务",
            "created_at": now,
        }
    ]
    session = _open_sync_db(root)
    try:
        with session.begin():
            job = SyncJob(
                job_id=job_id,
                source_id=source_id,
                full=1 if full else 0,
                status="queued",
                progress=0,
                current_stage="queued",
                created_at=now,
                events_json=json.dumps(events, ensure_ascii=False),
            )
            session.add(job)
            session.flush()
            _prune_finished_jobs_in_tx(session)
        row = session.execute(select(SyncJob).where(SyncJob.job_id == job_id)).scalar_one()
        return _row_to_sync_job(row)
    finally:
        session.close()


def get_sync_job(root: Path, job_id: str) -> dict[str, Any] | None:
    session = _open_sync_db(root)
    try:
        row = session.execute(select(SyncJob).where(SyncJob.job_id == job_id)).scalar_one_or_none()
        return _row_to_sync_job(row) if row else None
    finally:
        session.close()


def list_sync_jobs(
    root: Path,
    source_id: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    session = _open_sync_db(root)
    try:
        count_stmt = select(func.count()).select_from(SyncJob)
        stmt = select(SyncJob)
        if source_id:
            count_stmt = count_stmt.where(SyncJob.source_id == source_id)
            stmt = stmt.where(SyncJob.source_id == source_id)
        total = int(session.execute(count_stmt).scalar_one())
        stmt = stmt.order_by(SyncJob.created_at.desc())
        if limit > 0:
            stmt = stmt.limit(limit).offset(offset)
        elif offset > 0:
            stmt = stmt.offset(offset)
        rows = session.execute(stmt).scalars().all()
        items = [
            {k: v for k, v in _row_to_sync_job(r).items() if k != "result"}
            for r in rows
        ]
        return items, total
    finally:
        session.close()


def list_active_sync_jobs(root: Path) -> list[dict[str, Any]]:
    session = _open_sync_db(root)
    try:
        rows = (
            session.execute(
                select(SyncJob)
                .where(SyncJob.status.in_(["queued", "running"]))
                .order_by(SyncJob.created_at.asc())
            )
            .scalars()
            .all()
        )
        return [_row_to_sync_job(r) for r in rows]
    finally:
        session.close()


def append_sync_event(
    root: Path,
    job_id: str,
    *,
    stage: str,
    progress: int,
    message: str,
    status: str | None = None,
    error: str | None = None,
    warning: str | None = None,
    result: dict[str, Any] | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> None:
    now = utc_now_iso()
    session = _open_sync_db(root)
    try:
        with session.begin():
            row = session.execute(select(SyncJob).where(SyncJob.job_id == job_id)).scalar_one_or_none()
            if row:
                events = json.loads(row.events_json or "[]")
                events.append(
                    {
                        "seq": len(events) + 1,
                        "stage": stage,
                        "progress": progress,
                        "message": message,
                        "created_at": now,
                    }
                )
                row.current_stage = stage
                row.progress = progress
                if status is not None:
                    row.status = status
                if started_at is not None:
                    row.started_at = started_at
                if finished_at is not None:
                    row.finished_at = finished_at
                if error is not None:
                    row.error = error
                if warning is not None:
                    row.warning = warning
                if result is not None:
                    row.result_json = json.dumps(result, ensure_ascii=False)
                row.events_json = json.dumps(events, ensure_ascii=False)
                _prune_finished_jobs_in_tx(session)
    finally:
        session.close()


def supersede_stale_sync_chunks(
    root: Path,
    *,
    source_id: str | None = None,
    exclude_sync_job_id: str | None = None,
) -> int:
    """Mark leftover queued/running sync chunks from previous interrupted runs as superseded."""
    session = open_jobs_db(root)
    now = utc_now_iso()
    try:
        with session.begin():
            conds = [SyncChunkJob.status.in_(["queued", "running"])]
            if source_id is not None:
                conds.append(SyncChunkJob.source_id == source_id)
            if exclude_sync_job_id is not None:
                conds.append(SyncChunkJob.sync_job_id != exclude_sync_job_id)
            res = session.execute(
                update(SyncChunkJob)
                .where(*conds)
                .values(
                    status="superseded",
                    finished_at=now,
                    lease_token=None,
                    lease_expires_at=None,
                )
            )
            return int(res.rowcount or 0)
    finally:
        session.close()


def enqueue_sync_chunks(
    root: Path,
    *,
    sync_job_id: str,
    source_id: str | None,
    chunks: list[list[str]],
) -> list[str]:
    """Insert chunked sync tasks into sync_chunk_jobs and return their chunk_ids.

    Idempotent per `sync_job_id`: calling twice with the same id returns the rows already queued.
    """
    session = open_jobs_db(root)
    now = utc_now_iso()
    chunk_ids: list[str] = []
    total = len(chunks)
    try:
        with session.begin():
            existing = (
                session.execute(
                    select(SyncChunkJob.chunk_id)
                    .where(SyncChunkJob.sync_job_id == sync_job_id)
                    .order_by(SyncChunkJob.chunk_index.asc())
                )
                .scalars()
                .all()
            )
            if existing:
                return [str(cid) for cid in existing]
            cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            session.execute(
                delete(SyncChunkJob).where(
                    SyncChunkJob.status.in_(["succeeded", "failed"]),
                    SyncChunkJob.finished_at.is_not(None),
                    SyncChunkJob.finished_at < cutoff,
                )
            )
            for idx, keys in enumerate(chunks, start=1):
                cid = f"syncchk_{uuid.uuid4().hex[:10]}"
                chunk_ids.append(cid)
                session.add(
                    SyncChunkJob(
                        chunk_id=cid,
                        sync_job_id=sync_job_id,
                        source_id=source_id,
                        chunk_index=idx,
                        total_chunks=total,
                        source_keys_json=json.dumps(keys, ensure_ascii=False),
                        status="queued",
                        created_at=now,
                    )
                )
    finally:
        session.close()
    return chunk_ids


def enqueue_sync_index_job(
    root: Path,
    *,
    sync_job_id: str,
    source_id: str | None = None,
) -> str:
    """Enqueue a single index/AST job into sync_chunk_jobs so a worker executes run_index."""
    session = open_jobs_db(root)
    now = utc_now_iso()
    cid = f"syncidx_{uuid.uuid4().hex[:10]}"
    try:
        with session.begin():
            existing = session.execute(
                select(SyncChunkJob.chunk_id).where(
                    SyncChunkJob.sync_job_id == sync_job_id,
                    SyncChunkJob.chunk_id.like("syncidx_%"),
                )
            ).scalar_one_or_none()
            if existing:
                return str(existing)
            session.add(
                SyncChunkJob(
                    chunk_id=cid,
                    sync_job_id=sync_job_id,
                    source_id=source_id,
                    chunk_index=0,
                    total_chunks=1,
                    source_keys_json='["__index__"]',
                    status="queued",
                    created_at=now,
                )
            )
    finally:
        session.close()
    return cid


def get_sync_chunk_status(root: Path, chunk_id: str) -> dict[str, Any] | None:
    """Return status and parsed result for a single sync chunk/index job."""
    session = open_jobs_db(root)
    try:
        r = session.execute(select(SyncChunkJob).where(SyncChunkJob.chunk_id == chunk_id)).scalar_one_or_none()
        if r is None:
            return None
        return {
            "chunk_id": r.chunk_id,
            "status": r.status,
            "error_message": r.error_message,
            "result": json.loads(r.result_json or "{}"),
        }
    finally:
        session.close()


def claim_next_sync_chunk(
    root: Path,
    *,
    worker_id: str,
    lease_sec: int = 300,
) -> dict[str, Any] | None:
    """Atomically claim the next queued or expired sync chunk job."""
    session = open_jobs_db(root)
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat().replace("+00:00", "Z")
    lease_expires = (now_dt + timedelta(seconds=lease_sec)).isoformat().replace("+00:00", "Z")
    lease_token = uuid.uuid4().hex
    try:
        with session.begin():
            stmt = (
                select(SyncChunkJob)
                .where(
                    or_(
                        SyncChunkJob.status == "queued",
                        (SyncChunkJob.status == "running")
                        & SyncChunkJob.lease_expires_at.is_not(None)
                        & (SyncChunkJob.lease_expires_at <= now),
                    )
                )
                .order_by(SyncChunkJob.created_at.asc(), SyncChunkJob.chunk_index.asc())
                .limit(1)
            )
            if session.bind is not None and session.bind.dialect.name != "sqlite":
                stmt = stmt.with_for_update(skip_locked=True)
            row = session.execute(stmt).scalar_one_or_none()
            if not row:
                return None
            row.status = "running"
            row.worker_id = worker_id
            row.lease_token = lease_token
            row.lease_expires_at = lease_expires
            if row.started_at is None:
                row.started_at = now
            out = {
                "chunk_id": row.chunk_id,
                "sync_job_id": row.sync_job_id,
                "source_id": row.source_id,
                "chunk_index": row.chunk_index,
                "total_chunks": row.total_chunks,
                "source_keys_json": row.source_keys_json,
                "status": row.status,
                "worker_id": row.worker_id,
                "lease_token": row.lease_token,
                "lease_expires_at": row.lease_expires_at,
                "processed_count": row.processed_count,
                "failed_count": row.failed_count,
                "result_json": row.result_json,
                "error_message": row.error_message,
                "created_at": row.created_at,
                "started_at": row.started_at,
                "finished_at": row.finished_at,
                "source_keys": json.loads(row.source_keys_json),
            }
            return out
    finally:
        session.close()


def renew_sync_chunk_lease(
    root: Path,
    *,
    chunk_id: str,
    lease_token: str,
    lease_sec: int = 300,
) -> None:
    """Extend lease_expires_at for an actively executing sync chunk."""
    session = open_jobs_db(root)
    lease_expires = (
        datetime.now(timezone.utc) + timedelta(seconds=max(60, lease_sec))
    ).isoformat().replace("+00:00", "Z")
    try:
        with session.begin():
            session.execute(
                update(SyncChunkJob)
                .where(
                    SyncChunkJob.chunk_id == chunk_id,
                    SyncChunkJob.lease_token == lease_token,
                    SyncChunkJob.status == "running",
                )
                .values(lease_expires_at=lease_expires)
            )
    finally:
        session.close()


def finish_sync_chunk(
    root: Path,
    *,
    chunk_id: str,
    lease_token: str,
    ok: bool,
    processed_count: int = 0,
    failed_count: int = 0,
    result: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> None:
    """Mark a sync chunk job succeeded or failed."""
    session = open_jobs_db(root)
    now = utc_now_iso()
    try:
        with session.begin():
            session.execute(
                update(SyncChunkJob)
                .where(SyncChunkJob.chunk_id == chunk_id, SyncChunkJob.lease_token == lease_token)
                .values(
                    status="succeeded" if ok else "failed",
                    processed_count=processed_count,
                    failed_count=failed_count,
                    result_json=json.dumps(result or {}, ensure_ascii=False),
                    error_message=error_message,
                    finished_at=now,
                    lease_token=None,
                    lease_expires_at=None,
                )
            )
    finally:
        session.close()


def get_sync_chunks_status(root: Path, sync_job_id: str) -> list[dict[str, Any]]:
    """Return all sync_chunk_jobs belonging to `sync_job_id`."""
    session = open_jobs_db(root)
    try:
        rows = (
            session.execute(
                select(SyncChunkJob)
                .where(SyncChunkJob.sync_job_id == sync_job_id)
                .order_by(SyncChunkJob.chunk_index.asc())
            )
            .scalars()
            .all()
        )
        out = []
        for r in rows:
            item = {
                "chunk_id": r.chunk_id,
                "sync_job_id": r.sync_job_id,
                "source_id": r.source_id,
                "chunk_index": r.chunk_index,
                "total_chunks": r.total_chunks,
                "source_keys_json": r.source_keys_json,
                "status": r.status,
                "worker_id": r.worker_id,
                "lease_token": r.lease_token,
                "lease_expires_at": r.lease_expires_at,
                "processed_count": r.processed_count,
                "failed_count": r.failed_count,
                "result_json": r.result_json,
                "error_message": r.error_message,
                "created_at": r.created_at,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
                "result": json.loads(r.result_json or "{}"),
            }
            out.append(item)
        return out
    finally:
        session.close()
