"""Unified SQLite schema initialization and migration helpers for kb-cli."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from kb_cli.core.config import load_index_schema_sql
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.extraction.state import compute_llm_processing_state


def index_db_file(root: Path) -> Path:
    return root / "kb" / "index" / "index.sqlite"


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> bool:
    """Add `column` to `table` if missing; return True when added."""
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column in cols:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    return True


def migrate_index_db_in_tx(conn: sqlite3.Connection, root: Path) -> None:
    """Apply all index.db schema and column migrations inside an active transaction."""
    if ensure_column(conn, "docs_meta", "llm_processing_state", "TEXT NOT NULL DEFAULT 'not_processed'"):
        rows = conn.execute("SELECT doc_id, path FROM docs_meta").fetchall()
        for did, rel_path in rows:
            meta_path = root / rel_path / "doc.meta.json"
            md_path = root / rel_path / "doc.md"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
                    state = compute_llm_processing_state(meta, md_text, doc_dir=root / rel_path)
                except Exception:
                    state = "not_processed"
                conn.execute("UPDATE docs_meta SET llm_processing_state = ? WHERE doc_id = ?", (state, did))

    ensure_column(conn, "doc_relations", "status", "TEXT NOT NULL DEFAULT 'confirmed'")


def migrate_jobs_db(conn: sqlite3.Connection) -> None:
    """Ensure jobs.sqlite schema columns are up-to-date."""
    ensure_column(conn, "extraction_jobs", "mode", "TEXT NOT NULL DEFAULT 'submit'")
    ensure_column(conn, "extraction_jobs", "candidate_path", "TEXT")
    ensure_column(conn, "extraction_jobs", "model", "TEXT")
    ensure_column(conn, "extraction_jobs", "usage_json", "TEXT")
    ensure_column(conn, "job_events", "payload_json", "TEXT NOT NULL DEFAULT '{}'")
    ensure_column(conn, "worker_heartbeats", "active_job_id", "TEXT")
    ensure_column(conn, "worker_heartbeats", "meta_json", "TEXT NOT NULL DEFAULT '{}'")


def ensure_index_schema(conn: sqlite3.Connection, root: Path) -> None:
    """Ensure base index DDL is applied."""
    conn.executescript(load_index_schema_sql(root))


def open_index_db(
    root: Path,
    *,
    create: bool = False,
    check_rebuild_state: bool = False,
) -> tuple[sqlite3.Connection, int | None]:
    """Open index.db, ensuring schema & migrations are up-to-date."""
    db_path = index_db_file(root)
    if not create and not db_path.is_file():
        raise KBError(
            code="INDEX_NOT_READY",
            message="Index database not found. Run 'kb-cli index' or 'kb-cli pipeline run' first.",
            exit_code=EXIT_ERROR,
        )
    if create:
        db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if create:
            ensure_index_schema(conn, root)
        else:
            # Fast-path check: only run DDL/migrations if any expected column is missing
            docs_cols = {r[1] for r in conn.execute("PRAGMA table_info(docs_meta)").fetchall()}
            rel_cols = {r[1] for r in conn.execute("PRAGMA table_info(doc_relations)").fetchall()}
            if "llm_processing_state" not in docs_cols or "status" not in rel_cols:
                ensure_index_schema(conn, root)
                conn.execute("BEGIN IMMEDIATE")
                migrate_index_db_in_tx(conn, root)
                conn.commit()

        if check_rebuild_state:
            row = conn.execute("SELECT value FROM index_meta WHERE key = 'rebuild_state'").fetchone()
            if row and row["value"] == "in_progress":
                raise KBError(
                    code="INDEX_REBUILDING",
                    message="Index rebuild is currently in progress.",
                    exit_code=EXIT_ERROR,
                )

        gen_row = conn.execute("SELECT value FROM index_meta WHERE key = 'generation_id'").fetchone()
        gen_id = int(gen_row["value"]) if gen_row else None
        return conn, gen_id
    except Exception:
        conn.close()
        raise
