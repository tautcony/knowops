"""Background source sync job store and runner for Web UI progress & stage logs."""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import KBError
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.runner import run_pipeline

_MAX_FINISHED_JOBS = 50
_ACTIVE_STATUSES = {"queued", "running"}


def _jobs_path(root: Path) -> Path:
    return root / "kb" / "sources" / "sync-jobs.json"


def _load_jobs_unlocked(root: Path) -> list[dict[str, Any]]:
    path = _jobs_path(root)
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"Invalid sync job store: {path}")
    return data


def _save_jobs_unlocked(root: Path, jobs: list[dict[str, Any]]) -> None:
    path = _jobs_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    finished = [job for job in jobs if job["status"] not in _ACTIVE_STATUSES]
    finished_ids = {job["job_id"] for job in finished[:_MAX_FINISHED_JOBS]}
    retained = [job for job in jobs if job["status"] in _ACTIVE_STATUSES or job["job_id"] in finished_ids]
    temp_path = path.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(retained, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp_path, path)


def _extract_job_counts(job: dict[str, Any]) -> dict[str, int] | None:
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


def list_sync_jobs(
    root: Path,
    source_id: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    with workspace_lock(root / ".kb-cli" / "sync-jobs", exclusive=True):
        jobs = _load_jobs_unlocked(root)
    if source_id:
        jobs = [j for j in jobs if j.get("source_id") == source_id]
    total = len(jobs)
    sliced = jobs[offset : offset + limit] if limit > 0 else jobs[offset:]
    items = [
        {**{k: v for k, v in j.items() if k != "result"}, "counts": _extract_job_counts(j)}
        for j in sliced
    ]
    return items, total


def get_sync_job(root: Path, job_id: str) -> dict[str, Any] | None:
    with workspace_lock(root / ".kb-cli" / "sync-jobs", exclusive=True):
        jobs = _load_jobs_unlocked(root)
    for j in jobs:
        if j.get("job_id") == job_id:
            return {**j, "counts": _extract_job_counts(j)}
    return None


def create_sync_job(root: Path, *, source_id: str, full: bool = False) -> dict[str, Any]:
    now = utc_now_iso()
    job_id = f"sync_{uuid.uuid4().hex[:12]}"
    job: dict[str, Any] = {
        "job_id": job_id,
        "source_id": source_id,
        "full": full,
        "status": "queued",
        "progress": 0,
        "current_stage": "queued",
        "created_at": now,
        "started_at": None,
        "finished_at": None,
        "error": None,
        "warning": None,
        "events": [
            {
                "seq": 1,
                "stage": "queued",
                "progress": 0,
                "message": f"已提交数据源 {source_id} {'全量重扫' if full else '增量同步'}任务",
                "created_at": now,
            }
        ],
        "result": None,
    }
    with workspace_lock(root / ".kb-cli" / "sync-jobs", exclusive=True):
        jobs = _load_jobs_unlocked(root)
        jobs.insert(0, job)
        _save_jobs_unlocked(root, jobs)
    return job


def _append_event(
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
    with workspace_lock(root / ".kb-cli" / "sync-jobs", exclusive=True):
        jobs = _load_jobs_unlocked(root)
        for j in jobs:
            if j.get("job_id") != job_id:
                continue
            j["current_stage"] = stage
            j["progress"] = progress
            if status is not None:
                j["status"] = status
            if started_at is not None:
                j["started_at"] = started_at
            if finished_at is not None:
                j["finished_at"] = finished_at
            if error is not None:
                j["error"] = error
            if warning is not None:
                j["warning"] = warning
            if result is not None:
                j["result"] = result
            events = j.setdefault("events", [])
            events.append(
                {
                    "seq": len(events) + 1,
                    "stage": stage,
                    "progress": progress,
                    "message": message,
                    "created_at": now,
                }
            )
            break
        _save_jobs_unlocked(root, jobs)


def run_sync_job_sync(root: Path, *, job_id: str, source_id: str, full: bool = False) -> dict[str, Any]:
    """Run a queued job, or resume a previously interrupted one."""
    def _on_stage(stage: str, progress: int, msg: str, _detail: dict[str, Any] | None) -> None:
        _append_event(root, job_id, stage=stage, progress=progress, message=msg)

    with workspace_lock(root, exclusive=True):
        job = get_sync_job(root, job_id)
        if not job or job["status"] not in _ACTIVE_STATUSES:
            return (job or {}).get("result") or {}
        recovering = job["status"] == "running"
        _append_event(
            root, job_id, stage="prepare", progress=2, status="running",
            message="上次同步中断，从工作区状态恢复..." if recovering else "开始同步...",
            started_at=job.get("started_at") or utc_now_iso(),
        )

        try:
            result = run_pipeline(root, source_id=source_id, full=full, on_stage=_on_stage)
        except KBError as exc:
            meta = exc.details.get("meta") or {}
            proposed = meta.get("proposed") or []
            if exc.code == "HUMAN_LOCK_CONFLICT":
                payload = {"ok": True, "source_id": source_id, "pending_merge": proposed, "warning": exc.message, **exc.details}
                _append_event(
                    root, job_id, stage="done", progress=100, status="pending_merge",
                    message=f"同步完成，{len(proposed)} 篇文档待合并", warning=exc.message,
                    result=payload, finished_at=utc_now_iso(),
                )
                return payload

            partial = exc.code == "INGEST_FAILED" and bool(exc.details.get("index"))
            payload = {
                "ok": False, "source_id": source_id, "pending_merge": proposed,
                "error_code": exc.code, **exc.details,
            }
            _append_event(
                root, job_id, stage="done" if partial else "failed", progress=100,
                status="partial" if partial else "failed", message=exc.message,
                error=exc.message, result=payload, finished_at=utc_now_iso(),
            )
            raise
        except Exception as exc:
            _append_event(
                root, job_id, stage="failed", progress=100, status="failed",
                message=f"任务失败: {exc}", error=str(exc), finished_at=utc_now_iso(),
            )
            raise

        payload = {"ok": True, "source_id": source_id, "pending_merge": [], **result}
        _append_event(
            root, job_id, stage="done", progress=100, status="succeeded",
            message="同步与治理任务完成", result=payload, finished_at=utc_now_iso(),
        )
        return payload


def _schedule_job(root: Path, job: dict[str, Any]) -> None:
    def _runner() -> None:
        try:
            run_sync_job_sync(root, job_id=job["job_id"], source_id=job["source_id"], full=job["full"])
        except Exception:
            # The runner records failed jobs and their error details.
            pass

    thread = threading.Thread(target=_runner, name=f"sync-{job['job_id']}", daemon=True)
    thread.start()


def start_sync_job_background(root: Path, *, source_id: str, full: bool = False) -> dict[str, Any]:
    job = create_sync_job(root, source_id=source_id, full=full)
    _schedule_job(root, job)
    return job


def resume_sync_jobs(root: Path) -> None:
    with workspace_lock(root / ".kb-cli" / "sync-jobs", exclusive=True):
        try:
            jobs = _load_jobs_unlocked(root)
        except ValueError:
            path = _jobs_path(root)
            archived = root / ".kb-cli" / "sync-jobs" / f"unreadable-{uuid.uuid4().hex}.json"
            os.replace(path, archived)
            logging.getLogger(__name__).warning("Unreadable sync job history moved to %s", archived)
            return
    for job in reversed(jobs):
        if job["status"] in _ACTIVE_STATUSES:
            _schedule_job(root, job)
