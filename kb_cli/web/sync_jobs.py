"""Background source sync job store and runner for Web UI progress & stage logs."""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import KBError
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.runner import run_pipeline

_STORE_LOCK = threading.Lock()
_MAX_JOBS = 50


def _jobs_path(root: Path) -> Path:
    return root / "kb" / "sources" / "sync-jobs.json"


def _load_jobs_unlocked(root: Path) -> list[dict[str, Any]]:
    path = _jobs_path(root)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def _save_jobs_unlocked(root: Path, jobs: list[dict[str, Any]]) -> None:
    path = _jobs_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(jobs[:_MAX_JOBS], ensure_ascii=False, indent=2), encoding="utf-8")


def _extract_job_counts(job: dict[str, Any]) -> dict[str, int] | None:
    res = job.get("result")
    if not isinstance(res, dict):
        return None
    ingested = len((res.get("ingest") or {}).get("ingested") or [])
    failed_ingest = len((res.get("ingest") or {}).get("failed") or [])
    succeeded = len((res.get("meta") or {}).get("updated") or [])
    pending_merge = len(res.get("pending_merge") or [])
    unsupported = int((res.get("sync") or {}).get("unsupported_count") or 0)
    processed = ingested + failed_ingest + unsupported
    if processed == 0 and (succeeded > 0 or pending_merge > 0):
        processed = succeeded + pending_merge
    return {
        "processed_count": processed,
        "succeeded_count": succeeded,
        "pending_merge_count": pending_merge,
        "unsupported_count": unsupported,
    }


def list_sync_jobs(
    root: Path,
    source_id: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    with _STORE_LOCK:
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
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked(root)
    for j in jobs:
        if j.get("job_id") == job_id:
            return j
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
    with _STORE_LOCK:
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
    with _STORE_LOCK:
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
    """Execute a sync job synchronously (inside current thread) while updating stage logs."""
    _append_event(
        root,
        job_id,
        stage="prepare",
        progress=2,
        message="正在获取工作区锁并准备同步...",
        status="running",
        started_at=utc_now_iso(),
    )

    def _on_stage(stage: str, progress: int, msg: str, _detail: dict[str, Any] | None) -> None:
        _append_event(root, job_id, stage=stage, progress=progress, message=msg)

    try:
        with workspace_lock(root, exclusive=True):
            try:
                result = run_pipeline(root, source_id=source_id, full=full, on_stage=_on_stage)
                payload = {"ok": True, "source_id": source_id, "pending_merge": [], **result}
                _append_event(
                    root,
                    job_id,
                    stage="done",
                    progress=100,
                    message="同步与治理任务完成",
                    status="succeeded",
                    result=payload,
                    finished_at=utc_now_iso(),
                )
                return payload
            except KBError as exc:
                if exc.code == "HUMAN_LOCK_CONFLICT":
                    details = exc.details or {}
                    proposed = (details.get("meta") or {}).get("proposed") or []
                    payload = {
                        "ok": True,
                        "source_id": source_id,
                        "pending_merge": proposed,
                        "warning": exc.message,
                        **details,
                    }
                    _append_event(
                        root,
                        job_id,
                        stage="done",
                        progress=100,
                        message=f"同步完成（存在 {len(proposed)} 项待合并冲突）",
                        status="succeeded",
                        warning=exc.message,
                        result=payload,
                        finished_at=utc_now_iso(),
                    )
                    return payload
                raise
    except Exception as exc:
        _append_event(
            root,
            job_id,
            stage="failed",
            progress=100,
            message=f"任务失败: {exc}",
            status="failed",
            error=str(exc),
            finished_at=utc_now_iso(),
        )
        raise


def start_sync_job_background(root: Path, *, source_id: str, full: bool = False) -> dict[str, Any]:
    job = create_sync_job(root, source_id=source_id, full=full)
    job_id = job["job_id"]

    def _runner() -> None:
        try:
            run_sync_job_sync(root, job_id=job_id, source_id=source_id, full=full)
        except Exception:
            pass

    t = threading.Thread(target=_runner, name=f"kb-sync-{job_id}", daemon=True)
    t.start()
    return job
