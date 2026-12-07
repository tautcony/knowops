"""Persistent parent sync jobs and sync_chunk_jobs in .kb-cli/jobs.sqlite (SQLite WAL)."""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.extraction.queue import open_jobs_db

_MAX_FINISHED_JOBS = 50
_ACTIVE_STATUSES = ("queued", "running")


def _legacy_jobs_path(root: Path) -> Path:
    return root / "kb" / "sources" / "sync-jobs.json"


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
    """One-time import of legacy kb/sources/sync-jobs.json into .kb-cli/jobs.sqlite."""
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
    imported = 0
    conn = open_jobs_db(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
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
            conn.execute(
                """
                INSERT OR IGNORE INTO sync_jobs (
                    job_id, source_id, full, status, progress, current_stage,
                    created_at, started_at, finished_at, error, warning,
                    events_json, result_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    str(item.get("source_id") or ""),
                    1 if item.get("full") else 0,
                    status,
                    progress,
                    stage,
                    str(item.get("created_at") or now),
                    item.get("started_at"),
                    finished_at,
                    error,
                    item.get("warning"),
                    json.dumps(events, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                ),
            )
            imported += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    _cleanup_legacy_sync_artifacts(root)
    return imported


def _open_sync_db(root: Path) -> Any:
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


def _row_to_sync_job(row: Any) -> dict[str, Any]:
    result = json.loads(row["result_json"]) if row["result_json"] else None
    job = {
        "job_id": row["job_id"],
        "source_id": row["source_id"],
        "full": bool(row["full"]),
        "status": row["status"],
        "progress": int(row["progress"]),
        "current_stage": row["current_stage"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "error": row["error"],
        "warning": row["warning"],
        "events": json.loads(row["events_json"] or "[]"),
        "result": result,
    }
    job["counts"] = extract_job_counts(job)
    return job


def _prune_finished_jobs_in_tx(conn: Any) -> None:
    rows = conn.execute(
        """
        SELECT job_id FROM sync_jobs
        WHERE status NOT IN ('queued', 'running')
        ORDER BY created_at DESC
        LIMIT -1 OFFSET ?
        """,
        (_MAX_FINISHED_JOBS,),
    ).fetchall()
    for row in rows:
        conn.execute("DELETE FROM sync_jobs WHERE job_id = ?", (row["job_id"],))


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
    conn = _open_sync_db(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO sync_jobs (
                job_id, source_id, full, status, progress, current_stage,
                created_at, events_json
            ) VALUES (?, ?, ?, 'queued', 0, 'queued', ?, ?)
            """,
            (job_id, source_id, 1 if full else 0, now, json.dumps(events, ensure_ascii=False)),
        )
        _prune_finished_jobs_in_tx(conn)
        conn.execute("COMMIT")
        row = conn.execute("SELECT * FROM sync_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_sync_job(row)
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_sync_job(root: Path, job_id: str) -> dict[str, Any] | None:
    conn = _open_sync_db(root)
    try:
        row = conn.execute("SELECT * FROM sync_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_sync_job(row) if row else None
    finally:
        conn.close()


def list_sync_jobs(
    root: Path,
    source_id: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    conn = _open_sync_db(root)
    try:
        where = "WHERE source_id = ?" if source_id else ""
        params: list[Any] = [source_id] if source_id else []
        total = int(conn.execute(f"SELECT COUNT(*) FROM sync_jobs {where}", params).fetchone()[0])
        if limit > 0:
            rows = conn.execute(
                f"SELECT * FROM sync_jobs {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT * FROM sync_jobs {where} ORDER BY created_at DESC LIMIT -1 OFFSET ?",
                [*params, offset],
            ).fetchall()
        items = [
            {k: v for k, v in _row_to_sync_job(r).items() if k != "result"}
            for r in rows
        ]
        return items, total
    finally:
        conn.close()


def list_active_sync_jobs(root: Path) -> list[dict[str, Any]]:
    conn = _open_sync_db(root)
    try:
        rows = conn.execute(
            "SELECT * FROM sync_jobs WHERE status IN ('queued', 'running') ORDER BY created_at ASC"
        ).fetchall()
        return [_row_to_sync_job(r) for r in rows]
    finally:
        conn.close()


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
    conn = _open_sync_db(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM sync_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row:
            events = json.loads(row["events_json"] or "[]")
            events.append(
                {
                    "seq": len(events) + 1,
                    "stage": stage,
                    "progress": progress,
                    "message": message,
                    "created_at": now,
                }
            )
            conn.execute(
                """
                UPDATE sync_jobs
                SET current_stage = ?,
                    progress = ?,
                    status = COALESCE(?, status),
                    started_at = COALESCE(?, started_at),
                    finished_at = COALESCE(?, finished_at),
                    error = COALESCE(?, error),
                    warning = COALESCE(?, warning),
                    result_json = COALESCE(?, result_json),
                    events_json = ?
                WHERE job_id = ?
                """,
                (
                    stage,
                    progress,
                    status,
                    started_at,
                    finished_at,
                    error,
                    warning,
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    json.dumps(events, ensure_ascii=False),
                    job_id,
                ),
            )
            _prune_finished_jobs_in_tx(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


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
    conn = open_jobs_db(root)
    now = utc_now_iso()
    chunk_ids: list[str] = []
    total = len(chunks)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT chunk_id FROM sync_chunk_jobs WHERE sync_job_id = ? ORDER BY chunk_index ASC",
            (sync_job_id,),
        ).fetchall()
        if existing:
            conn.execute("COMMIT")
            return [str(row[0]) for row in existing]
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "DELETE FROM sync_chunk_jobs WHERE status IN ('succeeded', 'failed') AND finished_at IS NOT NULL AND finished_at < ?",
            (cutoff,),
        )
        for idx, keys in enumerate(chunks, start=1):
            cid = f"syncchk_{uuid.uuid4().hex[:10]}"
            chunk_ids.append(cid)
            conn.execute(
                """
                INSERT INTO sync_chunk_jobs (
                    chunk_id, sync_job_id, source_id, chunk_index, total_chunks,
                    source_keys_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
                """,
                (cid, sync_job_id, source_id, idx, total, json.dumps(keys, ensure_ascii=False), now),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return chunk_ids


def claim_next_sync_chunk(
    root: Path,
    *,
    worker_id: str,
    lease_sec: int = 300,
) -> dict[str, Any] | None:
    """Atomically claim the next queued or expired sync chunk job."""
    conn = open_jobs_db(root)
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat().replace("+00:00", "Z")
    lease_expires = (now_dt + timedelta(seconds=lease_sec)).isoformat().replace("+00:00", "Z")
    lease_token = uuid.uuid4().hex
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT * FROM sync_chunk_jobs
            WHERE status = 'queued'
               OR (status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
            ORDER BY created_at ASC, chunk_index ASC
            LIMIT 1
            """,
            (now,),
        ).fetchone()
        if not row:
            conn.execute("COMMIT")
            return None
        conn.execute(
            """
            UPDATE sync_chunk_jobs
            SET status = 'running', worker_id = ?, lease_token = ?, lease_expires_at = ?,
                started_at = COALESCE(started_at, ?)
            WHERE chunk_id = ?
            """,
            (worker_id, lease_token, lease_expires, now, row["chunk_id"]),
        )
        updated = conn.execute("SELECT * FROM sync_chunk_jobs WHERE chunk_id = ?", (row["chunk_id"],)).fetchone()
        conn.execute("COMMIT")
        out = dict(updated)
        out["source_keys"] = json.loads(out["source_keys_json"])
        return out
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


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
    conn = open_jobs_db(root)
    now = utc_now_iso()
    try:
        conn.execute(
            """
            UPDATE sync_chunk_jobs
            SET status = ?, processed_count = ?, failed_count = ?,
                result_json = ?, error_message = ?, finished_at = ?,
                lease_token = NULL, lease_expires_at = NULL
            WHERE chunk_id = ? AND lease_token = ?
            """,
            (
                "succeeded" if ok else "failed",
                processed_count,
                failed_count,
                json.dumps(result or {}, ensure_ascii=False),
                error_message,
                now,
                chunk_id,
                lease_token,
            ),
        )
    finally:
        conn.close()


def get_sync_chunks_status(root: Path, sync_job_id: str) -> list[dict[str, Any]]:
    """Return all sync_chunk_jobs belonging to `sync_job_id`."""
    conn = open_jobs_db(root)
    try:
        rows = conn.execute(
            "SELECT * FROM sync_chunk_jobs WHERE sync_job_id = ? ORDER BY chunk_index ASC",
            (sync_job_id,),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["result"] = json.loads(item.get("result_json") or "{}")
            out.append(item)
        return out
    finally:
        conn.close()
