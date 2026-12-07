"""Persistent extraction job queue in .kb-cli/jobs.sqlite (SQLite WAL)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.db import migrate_jobs_db
from kb_cli.core.doc_utils import find_doc_dir, read_source_code_for_meta, sha256_text, utc_now_iso
from kb_cli.core.extraction.profiles import resolve_profile, snapshot_profile_to_dir
from kb_cli.core.extraction.references import REFERENCE_MODE_AUTO, REFERENCE_MODE_EXPLICIT
from kb_cli.core.extraction.state import (
    compute_base_fingerprint,
    is_extraction_current_for_profile,
)
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.redact import redact_text

ACTIVE_JOB_STATUSES = ("queued", "running", "pending_merge")

_JOBS_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS extraction_jobs (
    job_id          TEXT PRIMARY KEY,
    doc_id          TEXT NOT NULL,
    base_revision   INTEGER NOT NULL,
    base_fingerprint TEXT NOT NULL,
    profile_id      TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    status          TEXT NOT NULL,
    phase           TEXT NOT NULL,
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

CREATE TABLE IF NOT EXISTS worker_heartbeats (
    worker_id       TEXT PRIMARY KEY,
    last_heartbeat  TEXT NOT NULL,
    status          TEXT NOT NULL
);
"""


def jobs_db_path(root: Path) -> Path:
    return root / ".kb-cli" / "jobs.sqlite"


def extraction_snapshots_root(root: Path) -> Path:
    return root / ".kb-cli" / "extract"


def extraction_job_dir(root: Path, job_id: str) -> Path:
    return extraction_snapshots_root(root) / job_id


def new_job_id() -> str:
    return f"enh-{uuid.uuid4().hex[:12]}"


_INIT_LOCK = threading.Lock()


def _connect(root: Path) -> sqlite3.Connection:
    db_path = jobs_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    with _INIT_LOCK:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='extraction_jobs'"
        ).fetchone()
        if row is None:
            conn.executescript(_JOBS_DDL)
        migrate_jobs_db(conn)
    return conn


def open_jobs_db(root: Path) -> sqlite3.Connection:
    """Open the extraction jobs DB with its schema/migrations applied.

    Core owns this database, so both the TUI supervisor and the web layer open it through
    here instead of importing each other.
    """
    return _connect(root)


def _iso_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["ref_doc_ids"] = json.loads(d.pop("ref_doc_ids_json", "[]") or "[]")
    raw_usage = d.pop("usage_json", None)
    d["usage"] = json.loads(raw_usage) if raw_usage else None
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
    conn = _connect(root)
    try:
        if event_id is not None:
            conn.execute(
                "UPDATE job_events SET phase = ?, event_type = ?, message = ?, payload_json = ?, created_at = ? WHERE event_id = ?",
                (phase, event_type, redacted_msg[:4000], payload_str, utc_now_iso(), event_id),
            )
            return event_id
        cur = conn.execute(
            "INSERT INTO job_events (job_id, phase, event_type, message, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, phase, event_type, redacted_msg[:4000], payload_str, utc_now_iso()),
        )
        return int(cur.lastrowid)
    finally:
        conn.close()



def upsert_worker_heartbeat(
    root: Path,
    worker_id: str,
    status: str = "idle",
    *,
    active_job_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    conn = _connect(root)
    try:
        if meta is None and active_job_id is None:
            conn.execute(
                """
                INSERT INTO worker_heartbeats (worker_id, last_heartbeat, status)
                VALUES (?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    last_heartbeat=excluded.last_heartbeat,
                    status=excluded.status
                """,
                (worker_id, utc_now_iso(), status),
            )
        else:
            existing = conn.execute(
                "SELECT active_job_id, meta_json FROM worker_heartbeats WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            merged_meta: dict[str, Any] = {}
            if existing and existing["meta_json"]:
                try:
                    merged_meta = json.loads(existing["meta_json"]) or {}
                except Exception:
                    merged_meta = {}
            if meta:
                merged_meta.update(meta)
            next_job_id = active_job_id if status == "active" else None
            conn.execute(
                """
                INSERT INTO worker_heartbeats (worker_id, last_heartbeat, status, active_job_id, meta_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    last_heartbeat=excluded.last_heartbeat,
                    status=excluded.status,
                    active_job_id=excluded.active_job_id,
                    meta_json=excluded.meta_json
                """,
                (
                    worker_id,
                    utc_now_iso(),
                    status,
                    next_job_id,
                    json.dumps(merged_meta, ensure_ascii=False),
                ),
            )
    finally:
        conn.close()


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
    conn = _connect(root)
    try:
        rows = conn.execute("SELECT worker_id, status, last_heartbeat, meta_json FROM worker_heartbeats").fetchall()
    finally:
        conn.close()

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

    conn = _connect(root)
    try:
        if idempotency_key:
            existing_idem = conn.execute(
                "SELECT * FROM extraction_jobs WHERE idempotency_key = ? LIMIT 1",
                (idempotency_key,),
            ).fetchone()
            if existing_idem:
                d = _row_to_dict(existing_idem)
                d["accepted"] = True
                d["already_active"] = True
                return d

        existing_active = conn.execute(
            "SELECT * FROM extraction_jobs WHERE doc_id = ? AND status IN ('queued', 'running', 'pending_merge') LIMIT 1",
            (doc_id,),
        ).fetchone()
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
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO extraction_jobs (
                    job_id, doc_id, base_revision, base_fingerprint,
                    profile_id, profile_version, status, phase,
                    attempt, max_attempts, available_at, submitted_at,
                    snapshot_dir, idempotency_key, ref_doc_ids_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', 'queued', 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    doc_id,
                    base_rev,
                    base_fp,
                    profile.profile_id,
                    profile.profile_version,
                    profile.max_attempts,
                    now,
                    now,
                    str(sdir),
                    idempotency_key,
                    json.dumps(list(ref_doc_ids or [])),
                ),
            )
            conn.execute(
                "INSERT INTO job_events (job_id, phase, event_type, message, created_at) VALUES (?, 'queued', 'submitted', ?, ?)",
                (job_id, f"Submitted job for {doc_id} with profile {profile.profile_id}", now),
            )
            conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            existing_active = conn.execute(
                "SELECT * FROM extraction_jobs WHERE doc_id = ? AND status IN ('queued', 'running', 'pending_merge') LIMIT 1",
                (doc_id,),
            ).fetchone()
            if existing_active:
                d = _row_to_dict(existing_active)
                d["accepted"] = True
                d["already_active"] = True
                return d
            raise

        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        d = _row_to_dict(row)
        d["accepted"] = True
        d["already_active"] = False
        return d
    finally:
        conn.close()



def claim_next_job(
    root: Path,
    *,
    worker_id: str,
    lease_sec: int = 120,
) -> dict[str, Any] | None:
    """Reclaim expired leases and atomically claim the next runnable job."""
    conn = _connect(root)
    try:
        now = utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")

        # Reclaim expired leases
        expired = conn.execute(
            "SELECT job_id, phase, attempt, max_attempts FROM extraction_jobs WHERE status = 'running' AND lease_expires_at < ?",
            (now,),
        ).fetchall()
        for erow in expired:
            ejob_id = erow["job_id"]
            if erow["phase"] != "index" and int(erow["attempt"]) >= int(erow["max_attempts"]):
                conn.execute(
                    """
                    UPDATE extraction_jobs
                    SET status = 'failed', phase = 'done', finished_at = ?,
                        lease_token = NULL, lease_expires_at = NULL,
                        error_code = 'LEASE_EXPIRED', error_message = 'Worker lease expired after max_attempts'
                    WHERE job_id = ?
                    """,
                    (now, ejob_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE extraction_jobs
                    SET status = 'queued', phase = CASE WHEN phase = 'index' THEN phase ELSE 'queued' END, available_at = ?,
                        lease_token = NULL, lease_expires_at = NULL,
                        error_code = 'LEASE_EXPIRED', error_message = 'Lease expired; requeued'
                    WHERE job_id = ?
                    """,
                    (now, ejob_id),
                )

        row = conn.execute(
            """
            SELECT * FROM extraction_jobs
            WHERE status = 'queued' AND available_at <= ?
            ORDER BY available_at ASC, submitted_at ASC
            LIMIT 1
            """,
            (now,),
        ).fetchone()
        if not row:
            conn.execute("COMMIT")
            return None

        job_id = row["job_id"]
        lease_token = uuid.uuid4().hex
        lease_exp = _iso_after(lease_sec)
        started = row["started_at"] or now
        conn.execute(
            """
            UPDATE extraction_jobs
            SET status = 'running', phase = CASE WHEN phase = 'index' THEN phase ELSE 'prepare' END,
                attempt = attempt + CASE WHEN phase = 'index' THEN 0 ELSE 1 END,
                lease_token = ?, lease_expires_at = ?, heartbeat_at = ?,
                started_at = ?
            WHERE job_id = ? AND status = 'queued'
            """,
            (lease_token, lease_exp, now, started, job_id),
        )
        conn.execute(
            "INSERT INTO job_events (job_id, phase, event_type, message, created_at) VALUES (?, 'prepare', 'claimed', ?, ?)",
            (job_id, f"Claimed by worker {worker_id}", now),
        )
        conn.execute("COMMIT")
        claimed = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_dict(claimed)
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()



def renew_lease(root: Path, *, job_id: str, lease_token: str, lease_sec: int = 120) -> bool:
    conn = _connect(root)
    try:
        now = utc_now_iso()
        exp = _iso_after(lease_sec)
        cur = conn.execute(
            """
            UPDATE extraction_jobs
            SET lease_expires_at = ?, heartbeat_at = ?
            WHERE job_id = ? AND lease_token = ? AND status = 'running'
            """,
            (exp, now, job_id, lease_token),
        )
        return cur.rowcount == 1
    finally:
        conn.close()



def update_job_phase(root: Path, *, job_id: str, lease_token: str, phase: str) -> None:
    conn = _connect(root)
    try:
        conn.execute(
            "UPDATE extraction_jobs SET phase = ?, heartbeat_at = ? WHERE job_id = ? AND lease_token = ?",
            (phase, utc_now_iso(), job_id, lease_token),
        )
    finally:
        conn.close()



def update_job_usage(
    root: Path,
    *,
    job_id: str,
    model: str | None = None,
    usage: dict[str, Any] | None = None,
) -> None:
    """Persist resolved model name and token usage JSON onto extraction_jobs."""
    conn = _connect(root)
    try:
        conn.execute(
            "UPDATE extraction_jobs SET model = ?, usage_json = ? WHERE job_id = ?",
            (
                model,
                json.dumps(usage, ensure_ascii=False) if usage is not None else None,
                job_id,
            ),
        )
    finally:
        conn.close()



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
    conn = _connect(root)
    try:
        now = utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT attempt, max_attempts FROM extraction_jobs WHERE job_id = ? AND lease_token = ?",
            (job_id, lease_token),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return "unknown"
        attempt = int(row["attempt"])
        max_attempts = int(row["max_attempts"])
        if transient and attempt < max_attempts:
            avail = _iso_after(backoff_sec * attempt)
            conn.execute(
                """
                UPDATE extraction_jobs
                SET status = 'queued', phase = 'queued', available_at = ?,
                    lease_token = NULL, lease_expires_at = NULL,
                    error_code = ?, error_message = ?
                WHERE job_id = ?
                """,
                (avail, error_code, redacted_err[:500], job_id),
            )
            new_status = "queued"
        else:
            conn.execute(
                """
                UPDATE extraction_jobs
                SET status = 'failed', phase = 'done', finished_at = ?,
                    lease_token = NULL, lease_expires_at = NULL,
                    error_code = ?, error_message = ?
                WHERE job_id = ?
                """,
                (now, error_code, redacted_err[:500], job_id),
            )
            new_status = "failed"
        conn.execute(
            "INSERT INTO job_events (job_id, phase, event_type, message, created_at) VALUES (?, 'done', ?, ?, ?)",
            (job_id, new_status, f"{error_code}: {redacted_err[:300]}", now),
        )
        conn.execute("COMMIT")
        return new_status
    finally:
        conn.close()



def defer_job_index_refresh(root: Path, job_id: str, error: str) -> None:
    """Requeue a committed publication for indexing without consuming an Agent attempt."""
    message, _ = redact_text(error)
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE extraction_jobs
            SET status = 'queued', phase = 'index', available_at = ?, finished_at = NULL,
                lease_token = NULL, lease_expires_at = NULL,
                error_code = 'INDEX_REFRESH_PENDING', error_message = ?
            WHERE job_id = ?
            """,
            (_iso_after(5), message[:500], job_id),
        )
        conn.execute(
            "INSERT INTO job_events (job_id, phase, event_type, message, created_at) VALUES (?, 'index', 'queued', ?, ?)",
            (job_id, f"Published document; index refresh will retry: {message[:300]}", utc_now_iso()),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def finish_job_status(
    root: Path,
    *,
    job_id: str,
    status: str,
    phase: str = "done",
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    conn = _connect(root)
    try:
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE extraction_jobs
            SET status = ?, phase = ?, finished_at = ?,
                lease_token = NULL, lease_expires_at = NULL,
                error_code = ?, error_message = ?
            WHERE job_id = ?
            """,
            (status, phase, now if status in ("succeeded", "failed", "cancelled", "superseded") else None, error_code, error_message, job_id),
        )
    finally:
        conn.close()



def list_jobs(
    root: Path,
    *,
    doc_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    conn = _connect(root)
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if doc_id:
            clauses.append("doc_id = ?")
            params.append(doc_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM extraction_jobs {where} ORDER BY submitted_at DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        workers = [
            dict(r)
            for r in conn.execute("SELECT * FROM worker_heartbeats ORDER BY last_heartbeat DESC").fetchall()
        ]
        return {"jobs": [_row_to_dict(r) for r in rows], "workers": workers}
    finally:
        conn.close()



def get_job_status(root: Path, job_id: str, *, after_event: int = 0) -> dict[str, Any]:
    conn = _connect(root)
    try:
        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise KBError(code="JOB_NOT_FOUND", message=f"Extraction job '{job_id}' not found.", exit_code=EXIT_ERROR)
        events = conn.execute(
            "SELECT event_id, phase, event_type, message, payload_json, created_at FROM job_events WHERE job_id = ? AND event_id > ? ORDER BY event_id ASC",
            (job_id, after_event),
        ).fetchall()
        d = _row_to_dict(row)
        d["events"] = [
            {
                "event_id": e["event_id"],
                "phase": e["phase"],
                "event_type": e["event_type"],
                "message": e["message"],
                "payload": json.loads(e["payload_json"] or "{}"),
                "created_at": e["created_at"],
            }
            for e in events
        ]
        return d
    finally:
        conn.close()



def retry_job(root: Path, job_id: str) -> dict[str, Any]:
    """Retry a failed/cancelled job by creating a new job reusing its snapshot if base_fingerprint matches."""
    conn = _connect(root)
    try:
        old = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not old:
            raise KBError(code="JOB_NOT_FOUND", message=f"Extraction job '{job_id}' not found.", exit_code=EXIT_ERROR)
        if old["status"] not in ("failed", "cancelled"):
            raise KBError(
                code="INVALID_JOB_STATE",
                message=f"Job '{job_id}' has status '{old['status']}'; only failed or cancelled jobs can be retried.",
                exit_code=EXIT_MERGE_CONFLICT,
            )
        doc_id = old["doc_id"]
        ph = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
        active = conn.execute(
            f"SELECT job_id FROM extraction_jobs WHERE doc_id = ? AND status IN ({ph}) LIMIT 1",
            [doc_id, *ACTIVE_JOB_STATUSES],
        ).fetchone()
        if active:
            raise KBError(
                code="JOB_ALREADY_ACTIVE",
                message=f"Document '{doc_id}' already has active job '{active['job_id']}'.",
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
        if cur_fp != old["base_fingerprint"]:
            raise KBError(
                code="VERSION_CONFLICT",
                message=f"Document '{doc_id}' has changed since job '{job_id}' was submitted; use 'extract submit' instead.",
                exit_code=EXIT_MERGE_CONFLICT,
            )

        new_id = new_job_id()
        new_sdir = extraction_job_dir(root, new_id)
        old_sdir = Path(old["snapshot_dir"])
        if old_sdir.is_dir():
            shutil.copytree(old_sdir, new_sdir)
        else:
            new_sdir.mkdir(parents=True, exist_ok=True)

        old_mode = old["mode"] if "mode" in old.keys() else "submit"
        now = utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO extraction_jobs (
                job_id, doc_id, base_revision, base_fingerprint,
                profile_id, profile_version, mode, status, phase,
                attempt, max_attempts, available_at, submitted_at,
                snapshot_dir, parent_job_id, ref_doc_ids_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id,
                doc_id,
                int((meta.get("governance") or {}).get("revision", 1)),
                cur_fp,
                old["profile_id"],
                old["profile_version"],
                old_mode,
                old["max_attempts"],
                now,
                now,
                str(new_sdir),
                job_id,
                old["ref_doc_ids_json"],
            ),
        )
        conn.execute(
            "INSERT INTO job_events (job_id, phase, event_type, message, created_at) VALUES (?, 'queued', 'retried', ?, ?)",
            (new_id, f"Retried from {job_id}", now),
        )
        conn.execute("COMMIT")
        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (new_id,)).fetchone()
        return {"ok": True, **_row_to_dict(row)}
    finally:
        conn.close()



def cancel_job(
    root: Path, job_id: str, *, reject_terminal: bool = False, reject_candidate: bool = False,
) -> dict[str, Any]:
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise KBError(code="JOB_NOT_FOUND", message=f"Extraction job '{job_id}' not found.", exit_code=EXIT_ERROR)
        if row["status"] in ("succeeded", "failed", "cancelled", "superseded"):
            if reject_terminal:
                raise KBError(
                    code="JOB_ALREADY_TERMINAL", message=f"Job '{job_id}' is already '{row['status']}'.",
                    exit_code=EXIT_MERGE_CONFLICT,
                )
            return _row_to_dict(row)
        if row["status"] != "pending_merge" and row["phase"] in ("publish", "index"):
            raise KBError(
                code="JOB_PUBLISH_CONFLICT", message=f"Job '{job_id}' is completing publication.",
                exit_code=EXIT_MERGE_CONFLICT,
            )
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE extraction_jobs
            SET status = 'cancelled', phase = 'done', finished_at = ?,
                lease_token = NULL, lease_expires_at = NULL
            WHERE job_id = ?
            """,
            (now, job_id),
        )
        conn.execute(
            "INSERT INTO job_events (job_id, phase, event_type, message, created_at) VALUES (?, 'done', ?, ?, ?)",
            (job_id, "rejected" if reject_candidate else "cancelled",
             "Extraction candidate rejected." if reject_candidate else "Job cancelled.", now),
        )
        updated = conn.execute("SELECT * FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
        conn.execute("COMMIT")
        return _row_to_dict(updated)
    finally:
        conn.close()


def has_online_local_workers(root: Path, *, stale_after_sec: int = 45) -> bool:
    """Return True if at least one local (127.0.0.1) worker is online."""
    import os

    conn = _connect(root)
    try:
        rows = conn.execute("SELECT worker_id, status, last_heartbeat, meta_json FROM worker_heartbeats").fetchall()
    finally:
        conn.close()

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
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except OSError:
                pass
        return True
    return False


def row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    """Convert an extraction_jobs row into the public API dictionary."""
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
    conn: sqlite3.Connection,
    job_id: str,
    *,
    phase: str,
    event_type: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> int:
    """Insert a job_events row using an existing connection."""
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
        running_job = running_by_job_id.get(str(active_job_id)) if active_job_id else None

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
    conn = _connect(root)
    try:
        if idempotency_key:
            idem_row = conn.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if idem_row:
                if request_hash is not None and idem_row["request_hash"] != request_hash:
                    raise KBError(
                        code="IDEMPOTENCY_CONFLICT",
                        message="Idempotency-Key reused with different payload.",
                        exit_code=EXIT_MERGE_CONFLICT,
                    )
                return {
                    "status_code": int(idem_row["status_code"]),
                    "payload": json.loads(idem_row["response_json"]),
                }

        cfg = load_config(root)
        taxonomy = load_taxonomy(root)
        profiles = (cfg.get("extraction") or {}).get("profiles") or {}

        results: list[dict[str, Any]] = []
        single_doc_mode = len(docs) == 1
        ph = ",".join("?" for _ in ACTIVE_JOB_STATUSES)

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

            active_row = conn.execute(
                f"SELECT * FROM extraction_jobs WHERE doc_id = ? AND status IN ({ph}) LIMIT 1",
                [doc_id, *ACTIVE_JOB_STATUSES],
            ).fetchone()
            if active_row:
                results.append(
                    {
                        "doc_id": doc_id,
                        "outcome": "already_active",
                        "job_id": active_row["job_id"],
                        "status": active_row["status"],
                        "profile_id": active_row["profile_id"],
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
            conn.execute("BEGIN IMMEDIATE")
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
                    doc_id,
                    current_rev,
                    base_fp,
                    pid,
                    prof_ver,
                    mode,
                    profile.max_attempts,
                    now,
                    json.dumps(ref_ids, ensure_ascii=False),
                    str(snap_dir),
                    now,
                ),
            )
            append_job_event(
                conn,
                job_id,
                phase="queued",
                event_type="submitted",
                message=f"Queued extraction job ({pid}, mode={mode}).",
                payload={"profile_id": pid, "profile_version": prof_ver, "base_revision": current_rev},
            )
            conn.execute("COMMIT")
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
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO idempotency_keys (idempotency_key, request_hash, status_code, response_json, created_at)
                VALUES (?, ?, 202, ?, ?)
                """,
                (idempotency_key, request_hash or "", json.dumps(payload, ensure_ascii=False), utc_now_iso()),
            )
            conn.execute("COMMIT")
        return {"status_code": 202, "payload": payload}
    finally:
        conn.close()

