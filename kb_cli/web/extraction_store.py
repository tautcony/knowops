"""SQLite WAL persistence for Agent knowledge extraction jobs (.kb-cli/jobs.sqlite)."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import sha256_text, utc_now_iso

EXTRACTION_JOBS_DDL = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=30000;

CREATE TABLE IF NOT EXISTS extraction_jobs (
    job_id          TEXT PRIMARY KEY,
    doc_id          TEXT NOT NULL,
    base_revision   INTEGER NOT NULL,
    base_fingerprint TEXT NOT NULL,
    profile_id      TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'submit',
    status          TEXT NOT NULL,
    phase           TEXT NOT NULL DEFAULT 'queued',
    attempt         INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL DEFAULT 3,
    available_at    TEXT NOT NULL DEFAULT '',
    lease_token     TEXT,
    lease_expires_at TEXT,
    heartbeat_at    TEXT,
    submitted_at    TEXT NOT NULL,
    started_at      TEXT,
    finished_at     TEXT,
    error_code      TEXT,
    error_message   TEXT,
    snapshot_dir    TEXT NOT NULL,
    candidate_path  TEXT,
    model           TEXT,
    usage_json      TEXT,
    idempotency_key TEXT,
    parent_job_id   TEXT,
    ref_doc_ids_json TEXT NOT NULL DEFAULT '[]'
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_active_doc_job
    ON extraction_jobs(doc_id)
    WHERE status IN ('queued', 'running', 'pending_merge');

CREATE INDEX IF NOT EXISTS idx_jobs_status_avail
    ON extraction_jobs(status, available_at, submitted_at);

CREATE TABLE IF NOT EXISTS job_events (
    event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          TEXT NOT NULL,
    phase           TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    message         TEXT NOT NULL,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_events_job
    ON job_events(job_id, event_id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    request_hash    TEXT NOT NULL,
    status_code     INTEGER NOT NULL,
    response_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_heartbeats (
    worker_id       TEXT PRIMARY KEY,
    last_heartbeat  TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'idle',
    active_job_id   TEXT,
    meta_json       TEXT NOT NULL DEFAULT '{}'
);
"""

ACTIVE_JOB_STATUSES = ("queued", "running", "pending_merge")


def jobs_db_path(root: Path) -> Path:
    return root / ".kb-cli" / "jobs.sqlite"


def extraction_job_dir(root: Path, job_id: str) -> Path:
    return root / ".kb-cli" / "extract" / job_id


from kb_cli.core.db import migrate_jobs_db


def open_jobs_db(root: Path) -> sqlite3.Connection:
    db_path = jobs_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.executescript(EXTRACTION_JOBS_DDL)
    migrate_jobs_db(conn)
    return conn


def row_to_job(row: sqlite3.Row) -> dict[str, Any]:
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
        "candidate_path": row["candidate_path"] if "candidate_path" in keys else None,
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
    conn: sqlite3.Connection,
    job_id: str,
    *,
    phase: str,
    event_type: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO job_events (job_id, phase, event_type, message, payload_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            phase,
            event_type,
            message,
            json.dumps(payload or {}, ensure_ascii=False),
            utc_now_iso(),
        ),
    )
    return int(cur.lastrowid)


def new_job_id() -> str:
    return f"enh_{uuid.uuid4().hex[:12]}"


def compute_profile_version(profile: dict[str, Any], skills_contents: dict[str, str]) -> str:
    payload = json.dumps({"profile": profile, "skills": skills_contents}, sort_keys=True, ensure_ascii=False)
    return sha256_text(payload)[:16]


def get_latest_worker_heartbeat(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM worker_heartbeats ORDER BY last_heartbeat DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    keys = set(row.keys())
    return {
        "worker_id": row["worker_id"],
        "status": row["status"],
        "active_job_id": row["active_job_id"] if "active_job_id" in keys else None,
        "last_heartbeat_at": row["last_heartbeat"],
        "meta": json.loads((row["meta_json"] if "meta_json" in keys else None) or "{}"),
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


def _is_local_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def get_worker_summary(conn: sqlite3.Connection, stale_after_sec: int = 45) -> dict[str, Any]:
    """Return counts and details of online workers (active/idle) from worker_heartbeats."""
    rows = conn.execute(
        "SELECT worker_id, status, last_heartbeat, meta_json FROM worker_heartbeats ORDER BY last_heartbeat DESC"
    ).fetchall()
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


def get_worker_groups_snapshot(conn: sqlite3.Connection, stale_after_sec: int = 45) -> dict[str, Any]:
    """Return grouped worker status, active jobs, processed counts, and queue summary."""
    now = datetime.now(timezone.utc)

    queue_counts = {"queued": 0, "running": 0, "pending_merge": 0, "succeeded": 0, "failed": 0}
    for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM extraction_jobs GROUP BY status").fetchall():
        st = str(row["status"])
        if st in queue_counts:
            queue_counts[st] = int(row["cnt"])

    running_by_worker: dict[str, dict[str, Any]] = {}
    running_by_job_id: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        """
        SELECT job_id, doc_id, profile_id, status, phase, lease_token, started_at, heartbeat_at
        FROM extraction_jobs
        WHERE status = 'running'
        """
    ).fetchall():
        item = dict(row)
        running_by_job_id[str(item["job_id"])] = item
        if item.get("lease_token"):
            wid = str(item["lease_token"]).split(":", 1)[0]
            running_by_worker[wid] = item

    hb_rows = conn.execute(
        "SELECT * FROM worker_heartbeats ORDER BY last_heartbeat DESC"
    ).fetchall()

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
        running_job = running_by_worker.get(wid) or (running_by_job_id.get(str(active_job_id)) if active_job_id else None)

        effective_status = raw_status
        if not is_online:
            effective_status = "stopped" if (raw_status == "stopped" or local_pid_dead) else "stale"
        elif running_job:
            effective_status = "active"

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
    # Sort online first, then by last_heartbeat_at descending cleanly.
    groups.sort(key=lambda g: (g["online"], g["last_heartbeat_at"] or ""), reverse=True)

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
