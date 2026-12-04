"""SQLite WAL persistence for Agent knowledge extraction jobs (.kb-cli/jobs.sqlite)."""

from __future__ import annotations

import json
import sqlite3
import uuid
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


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def open_jobs_db(root: Path) -> sqlite3.Connection:
    db_path = jobs_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.executescript(EXTRACTION_JOBS_DDL)
    _ensure_column(conn, "extraction_jobs", "mode", "TEXT NOT NULL DEFAULT 'submit'")
    _ensure_column(conn, "extraction_jobs", "candidate_path", "TEXT")
    _ensure_column(conn, "job_events", "payload_json", "TEXT NOT NULL DEFAULT '{}'")

    hb_cols = {r[1] for r in conn.execute("PRAGMA table_info(worker_heartbeats)").fetchall()}
    if "last_heartbeat_at" in hb_cols:
        hb_expr = "COALESCE(NULLIF(last_heartbeat, ''), last_heartbeat_at, '')" if "last_heartbeat" in hb_cols else "COALESCE(last_heartbeat_at, '')"
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS worker_heartbeats_new (
                worker_id       TEXT PRIMARY KEY,
                last_heartbeat  TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'idle',
                active_job_id   TEXT,
                meta_json       TEXT NOT NULL DEFAULT '{{}}'
            );
            INSERT OR REPLACE INTO worker_heartbeats_new (worker_id, last_heartbeat, status, active_job_id, meta_json)
            SELECT
                worker_id,
                {hb_expr},
                COALESCE(status, 'idle'),
                active_job_id,
                COALESCE(meta_json, '{{}}')
            FROM worker_heartbeats;
            DROP TABLE worker_heartbeats;
            ALTER TABLE worker_heartbeats_new RENAME TO worker_heartbeats;
            """
        )
    else:
        _ensure_column(conn, "worker_heartbeats", "last_heartbeat", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "worker_heartbeats", "active_job_id", "TEXT")
        _ensure_column(conn, "worker_heartbeats", "meta_json", "TEXT NOT NULL DEFAULT '{}'")

    # Migrate any legacy `jobs` table rows into `extraction_jobs`
    legacy = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
    ).fetchone()
    if legacy:
        conn.execute(
            """
            INSERT OR IGNORE INTO extraction_jobs (
                job_id, doc_id, base_revision, base_fingerprint, profile_id, profile_version,
                mode, status, phase, attempt, max_attempts, available_at, heartbeat_at,
                submitted_at, started_at, finished_at, error_code, error_message,
                snapshot_dir, candidate_path, parent_job_id, ref_doc_ids_json
            )
            SELECT
                job_id, doc_id, base_revision, base_fingerprint, profile_id, profile_version,
                mode, status, phase, attempt, max_attempts, created_at, last_heartbeat_at,
                created_at, started_at, finished_at, error_code, error_message,
                snapshot_dir, candidate_path, parent_job_id, reference_doc_ids_json
            FROM jobs
            """
        )
        conn.commit()
    return conn


def row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    keys = set(row.keys())
    ref_raw = row["ref_doc_ids_json"] if "ref_doc_ids_json" in keys else (row["reference_doc_ids_json"] if "reference_doc_ids_json" in keys else "[]")
    created_val = row["submitted_at"] if "submitted_at" in keys else row["created_at"]
    hb_val = row["heartbeat_at"] if "heartbeat_at" in keys else (row["last_heartbeat_at"] if "last_heartbeat_at" in keys else None)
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
        "reference_doc_ids": json.loads(ref_raw or "[]"),
        "snapshot_dir": row["snapshot_dir"],
        "candidate_path": row["candidate_path"] if "candidate_path" in keys else None,
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "parent_job_id": row["parent_job_id"],
        "created_at": created_val,
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "last_heartbeat_at": hb_val,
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
    cols = {r[1] for r in conn.execute("PRAGMA table_info(worker_heartbeats)").fetchall()}
    hb_col = "last_heartbeat" if "last_heartbeat" in cols else "last_heartbeat_at"
    row = conn.execute(
        f"SELECT * FROM worker_heartbeats ORDER BY {hb_col} DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    keys = set(row.keys())
    hb_val = row["last_heartbeat"] if "last_heartbeat" in keys and row["last_heartbeat"] else (row["last_heartbeat_at"] if "last_heartbeat_at" in keys else None)
    return {
        "worker_id": row["worker_id"],
        "status": row["status"],
        "active_job_id": row["active_job_id"] if "active_job_id" in keys else None,
        "last_heartbeat_at": hb_val,
        "meta": json.loads((row["meta_json"] if "meta_json" in keys else None) or "{}"),
    }
