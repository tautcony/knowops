"""SQLite WAL persistence for Agent knowledge enhancement jobs (.kb-cli/jobs.sqlite)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import sha256_text, utc_now_iso

ENHANCE_JOBS_DDL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
    base_fingerprint TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'submit',
    status TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'queued',
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    reference_doc_ids_json TEXT NOT NULL DEFAULT '[]',
    snapshot_dir TEXT NOT NULL,
    candidate_path TEXT,
    error_code TEXT,
    error_message TEXT,
    parent_job_id TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    last_heartbeat_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_doc_status ON jobs(doc_id, status);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);

CREATE TABLE IF NOT EXISTS job_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    phase TEXT NOT NULL,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES jobs(job_id)
);

CREATE INDEX IF NOT EXISTS idx_job_events_job_id ON job_events(job_id, event_id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_heartbeats (
    worker_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    active_job_id TEXT,
    last_heartbeat_at TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
"""

ACTIVE_JOB_STATUSES = ("queued", "running", "pending_merge")


def jobs_db_path(root: Path) -> Path:
    return root / ".kb-cli" / "jobs.sqlite"


def enhance_job_dir(root: Path, job_id: str) -> Path:
    return root / ".kb-cli" / "enhance" / job_id


def open_jobs_db(root: Path) -> sqlite3.Connection:
    db_path = jobs_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(ENHANCE_JOBS_DDL)
    return conn


def row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "job_id": row["job_id"],
        "doc_id": row["doc_id"],
        "base_revision": row["base_revision"],
        "base_fingerprint": row["base_fingerprint"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "mode": row["mode"],
        "status": row["status"],
        "phase": row["phase"],
        "attempt": row["attempt"],
        "max_attempts": row["max_attempts"],
        "reference_doc_ids": json.loads(row["reference_doc_ids_json"] or "[]"),
        "snapshot_dir": row["snapshot_dir"],
        "candidate_path": row["candidate_path"],
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "parent_job_id": row["parent_job_id"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "last_heartbeat_at": row["last_heartbeat_at"],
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
        "SELECT * FROM worker_heartbeats ORDER BY last_heartbeat_at DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    return {
        "worker_id": row["worker_id"],
        "status": row["status"],
        "active_job_id": row["active_job_id"],
        "last_heartbeat_at": row["last_heartbeat_at"],
        "meta": json.loads(row["meta_json"] or "{}"),
    }
