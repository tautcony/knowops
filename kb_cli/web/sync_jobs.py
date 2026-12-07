"""Thin Web HTTP trigger & background thread runner for source sync jobs."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import KBError
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.pipeline.sync_queue import (
    append_sync_event,
    create_sync_job,
    get_sync_job,
    import_legacy_sync_jobs,
    list_active_sync_jobs,
    list_sync_jobs,
    supersede_stale_sync_chunks,
)

__all__ = [
    "create_sync_job",
    "get_sync_job",
    "list_sync_jobs",
    "resume_sync_jobs",
    "run_sync_job_sync",
    "start_sync_job_background",
]

_ACTIVE_STATUSES = {"queued", "running"}


def run_sync_job_sync(root: Path, *, job_id: str, source_id: str, full: bool = False) -> dict[str, Any]:
    """Run a queued job, or resume a previously interrupted one."""
    def _on_stage(stage: str, progress: int, msg: str, _detail: dict[str, Any] | None) -> None:
        append_sync_event(root, job_id, stage=stage, progress=progress, message=msg)

    job = get_sync_job(root, job_id)
    if not job or job["status"] not in _ACTIVE_STATUSES:
        return (job or {}).get("result") or {}
    recovering = job["status"] == "running"
    append_sync_event(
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
            append_sync_event(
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
        append_sync_event(
            root, job_id, stage="done" if partial else "failed", progress=100,
            status="partial" if partial else "failed", message=exc.message,
            error=exc.message, result=payload, finished_at=utc_now_iso(),
        )
        raise
    except Exception as exc:
        append_sync_event(
            root, job_id, stage="failed", progress=100, status="failed",
            message=f"任务失败: {exc}", error=str(exc), finished_at=utc_now_iso(),
        )
        raise

    payload = {"ok": True, "source_id": source_id, "pending_merge": [], **result}
    append_sync_event(
        root, job_id, stage="done", progress=100, status="succeeded",
        message="同步与治理任务完成", result=payload, finished_at=utc_now_iso(),
    )
    return payload


def _schedule_job(root: Path, job: dict[str, Any]) -> None:
    def _runner() -> None:
        try:
            run_sync_job_sync(root, job_id=job["job_id"], source_id=job["source_id"], full=job["full"])
        except Exception:
            pass

    thread = threading.Thread(target=_runner, name=f"sync-{job['job_id']}", daemon=True)
    thread.start()


def start_sync_job_background(root: Path, *, source_id: str, full: bool = False) -> dict[str, Any]:
    job = create_sync_job(root, source_id=source_id, full=full)
    _schedule_job(root, job)
    return job


def resume_sync_jobs(root: Path) -> None:
    import_legacy_sync_jobs(root)
    supersede_stale_sync_chunks(root)
    for job in list_active_sync_jobs(root):
        _schedule_job(root, job)
