"""Unified SQLite schema initialization and migration helpers for kb-cli."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterator, Sequence

from kb_cli.core.config import load_index_schema_sql
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.extraction.state import (
    compute_base_fingerprint,
    compute_llm_processing_state,
)


def index_db_file(root: Path) -> Path:
    return root / "kb" / "index" / "index.sqlite"


# SQLite caps the bound parameters of one statement (32766 on common builds).
SQL_BATCH_SIZE = 500


def chunked(values: Sequence[Any], size: int = SQL_BATCH_SIZE) -> Iterator[Sequence[Any]]:
    """Split values for IN (...) lists so a large result never exceeds the variable limit."""
    for start in range(0, len(values), size):
        yield values[start : start + size]


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> bool:
    """Add `column` to `table` if missing; return True when added."""
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column in cols:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    return True


_SYMBOL_TAGS_DDL = """
CREATE TABLE IF NOT EXISTS symbol_tags (
    symbol_id       TEXT NOT NULL,
    tag             TEXT NOT NULL,
    tag_lower       TEXT NOT NULL,
    namespace       TEXT NOT NULL DEFAULT 'topic',
    origin          TEXT NOT NULL DEFAULT 'ast',
    PRIMARY KEY (symbol_id, tag_lower)
)
"""


_DOC_REFERENCE_DEPS_DDL = """
CREATE TABLE IF NOT EXISTS doc_reference_deps (
    dependent_doc_id TEXT NOT NULL,
    reference_doc_id TEXT NOT NULL,
    base_fingerprint TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (dependent_doc_id, reference_doc_id)
)
"""


def _namespace_of(tag: str) -> str:
    """Derive the namespace of a tag, falling back to the open `topic` namespace."""
    prefix, sep, _value = tag.partition(":")
    if sep and prefix and prefix[0].islower() and all(ch.isalnum() or ch == "_" for ch in prefix):
        return prefix
    return "topic"


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        is not None
    )


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_step_1_docs_metadata_columns(conn: sqlite3.Connection) -> None:
    """Step 1: Add independent metadata columns to docs_meta (no dependencies)."""
    if not _table_exists(conn, "docs_meta"):
        return
    ensure_column(conn, "docs_meta", "source_file_path", "TEXT")
    ensure_column(conn, "docs_meta", "markdown_links_json", "TEXT NOT NULL DEFAULT '[]'")


def _migrate_step_2_tag_tables(conn: sqlite3.Connection) -> None:
    """Step 2: Upgrade doc_tags columns before creating tag indexes, and ensure symbol_tags."""
    if _table_exists(conn, "doc_tags"):
        added_namespace = ensure_column(conn, "doc_tags", "namespace", "TEXT NOT NULL DEFAULT 'topic'")
        ensure_column(conn, "doc_tags", "origin", "TEXT NOT NULL DEFAULT 'rule'")
        ensure_column(conn, "doc_tags", "confidence", "REAL")
        if added_namespace:
            for did, tag, tag_lower in conn.execute("SELECT doc_id, tag, tag_lower FROM doc_tags").fetchall():
                conn.execute(
                    "UPDATE doc_tags SET namespace = ? WHERE doc_id = ? AND tag_lower = ?",
                    (_namespace_of(tag), did, tag_lower),
                )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_tags_namespace ON doc_tags(namespace)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_doc_tags_origin ON doc_tags(origin)")
    conn.execute(_SYMBOL_TAGS_DDL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_symbol_tags_lower ON symbol_tags(tag_lower)")


def _migrate_step_3_graph_projection(conn: sqlite3.Connection) -> None:
    """Step 3: Reset superseded graph projection tables and mark projection pending when needed."""
    graph_edge_cols = _table_columns(conn, "graph_edges")
    graph_tables_exist = all(_table_exists(conn, t) for t in ("graph_nodes", "graph_edges", "graph_evidence"))
    graph_schema_reset = not graph_tables_exist
    if graph_edge_cols and not {"resolution_state", "review_state", "origins_json"} <= graph_edge_cols:
        conn.execute("DROP TABLE IF EXISTS graph_evidence")
        conn.execute("DROP TABLE IF EXISTS graph_edges")
        conn.execute("DROP TABLE IF EXISTS graph_nodes")
        graph_schema_reset = True

    if not _table_exists(conn, "index_meta"):
        return
    projection_state = conn.execute(
        "SELECT value FROM index_meta WHERE key = 'graph_projection_state'"
    ).fetchone()
    if graph_schema_reset or (
        projection_state is None
        and graph_tables_exist
        and not conn.execute("SELECT 1 FROM graph_edges LIMIT 1").fetchone()
    ):
        conn.execute(
            "INSERT OR REPLACE INTO index_meta(key, value) VALUES('graph_projection_state', 'pending')"
        )


def _migrate_step_4_reference_deps(conn: sqlite3.Connection, root: Path) -> None:
    """Step 4: Backfill docs_meta.base_fingerprint and ensure doc_reference_deps (prerequisite for Step 5)."""
    if _table_exists(conn, "docs_meta") and ensure_column(conn, "docs_meta", "base_fingerprint", "TEXT"):
        rows = conn.execute("SELECT doc_id, path FROM docs_meta").fetchall()
        for did, rel_path in rows:
            meta_path = root / rel_path / "doc.meta.json"
            md_path = root / rel_path / "doc.md"
            if not meta_path.is_file() or not md_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                base_md = md_path.read_text(encoding="utf-8")
                fingerprint = compute_base_fingerprint(
                    category=str(meta.get("category") or ""),
                    scenario=str(meta.get("scenario") or ""),
                    source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
                    base_md=base_md,
                )
            except Exception:
                continue
            conn.execute("UPDATE docs_meta SET base_fingerprint = ? WHERE doc_id = ?", (fingerprint, did))
    conn.execute(_DOC_REFERENCE_DEPS_DDL)
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_doc_reference_deps_ref
        ON doc_reference_deps(reference_doc_id)
        """
    )


def _migrate_step_5_llm_processing_state(conn: sqlite3.Connection, root: Path) -> None:
    """Step 5: Backfill docs_meta.llm_processing_state (depends on Step 4 base_fingerprint & doc_reference_deps)."""
    if not _table_exists(conn, "docs_meta"):
        return
    if ensure_column(conn, "docs_meta", "llm_processing_state", "TEXT NOT NULL DEFAULT 'not_processed'"):
        rows = conn.execute("SELECT doc_id, path FROM docs_meta").fetchall()
        for did, rel_path in rows:
            meta_path = root / rel_path / "doc.meta.json"
            md_path = root / rel_path / "doc.md"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
                    state = compute_llm_processing_state(meta, md_text, doc_dir=root / rel_path, index_conn=conn)
                except Exception:
                    state = "not_processed"
                conn.execute("UPDATE docs_meta SET llm_processing_state = ? WHERE doc_id = ?", (state, did))


def migrate_index_db_in_tx(conn: sqlite3.Connection, root: Path) -> None:
    """Run all index schema/column migrations in explicit dependency order inside an active tx."""
    _migrate_step_1_docs_metadata_columns(conn)
    _migrate_step_2_tag_tables(conn)
    _migrate_step_3_graph_projection(conn)
    _migrate_step_4_reference_deps(conn, root)
    _migrate_step_5_llm_processing_state(conn, root)


def migrate_jobs_db(conn: sqlite3.Connection) -> None:
    """Ensure jobs.sqlite schema columns are up-to-date."""
    ensure_column(conn, "extraction_jobs", "mode", "TEXT NOT NULL DEFAULT 'submit'")
    ensure_column(conn, "extraction_jobs", "candidate_path", "TEXT")
    ensure_column(conn, "extraction_jobs", "model", "TEXT")
    ensure_column(conn, "extraction_jobs", "usage_json", "TEXT")
    ensure_column(conn, "job_events", "payload_json", "TEXT NOT NULL DEFAULT '{}'")
    ensure_column(conn, "worker_heartbeats", "active_job_id", "TEXT")
    ensure_column(conn, "worker_heartbeats", "meta_json", "TEXT NOT NULL DEFAULT '{}'")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            idempotency_key TEXT PRIMARY KEY,
            request_hash    TEXT NOT NULL,
            status_code     INTEGER NOT NULL,
            response_json   TEXT NOT NULL,
            created_at      TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_chunk_jobs (
            chunk_id         TEXT PRIMARY KEY,
            sync_job_id      TEXT NOT NULL,
            source_id        TEXT,
            chunk_index      INTEGER NOT NULL,
            total_chunks     INTEGER NOT NULL,
            source_keys_json TEXT NOT NULL,
            status           TEXT NOT NULL DEFAULT 'queued',
            worker_id        TEXT,
            lease_token      TEXT,
            lease_expires_at TEXT,
            processed_count  INTEGER NOT NULL DEFAULT 0,
            failed_count     INTEGER NOT NULL DEFAULT 0,
            result_json      TEXT NOT NULL DEFAULT '{}',
            error_message    TEXT,
            created_at       TEXT NOT NULL,
            started_at       TEXT,
            finished_at      TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_chunk_status ON sync_chunk_jobs(status, created_at)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_jobs (
            job_id        TEXT PRIMARY KEY,
            source_id     TEXT NOT NULL,
            full          INTEGER NOT NULL DEFAULT 0,
            status        TEXT NOT NULL,
            progress      INTEGER NOT NULL DEFAULT 0,
            current_stage TEXT NOT NULL DEFAULT 'queued',
            created_at    TEXT NOT NULL,
            started_at    TEXT,
            finished_at   TEXT,
            error         TEXT,
            warning       TEXT,
            events_json   TEXT NOT NULL DEFAULT '[]',
            result_json   TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_jobs_source ON sync_jobs(source_id, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_jobs_status ON sync_jobs(status, created_at DESC)")


_INDEX_DATA_TABLES = (
    "doc_relations",
    "graph_evidence",
    "graph_edges",
    "graph_nodes",
    "doc_reference_deps",
    "doc_entities",
    "doc_tags",
    "symbol_tags",
    "code_edges",
    "code_symbols",
    "docs_meta",
)


def ensure_index_schema(conn: sqlite3.Connection, root: Path) -> None:
    """Ensure base index DDL is applied."""
    conn.executescript(load_index_schema_sql(root))


def _check_legacy_index_schema(conn: sqlite3.Connection) -> None:
    """Reject legacy index schemas that require a full ``kb-cli index --rebuild``."""
    if _table_exists(conn, "doc_relations"):
        raise KBError(
            code="INDEX_REBUILD_REQUIRED",
            message="Legacy index schema detected (contains deprecated 'doc_relations' table). Run 'kb-cli index --rebuild' to upgrade.",
            exit_code=EXIT_ERROR,
        )
    docs_cols = _table_columns(conn, "docs_meta")
    tag_cols = _table_columns(conn, "doc_tags")
    if "tag_type" in docs_cols or "is_curated" in tag_cols:
        raise KBError(
            code="INDEX_REBUILD_REQUIRED",
            message="Legacy index schema detected (contains deprecated 'tag_type' or 'is_curated' column). Run 'kb-cli index --rebuild' to upgrade.",
            exit_code=EXIT_ERROR,
        )


def _needs_index_migration(conn: sqlite3.Connection) -> bool:
    """Fast-path check: return True when any expected table or column is missing."""
    docs_cols = _table_columns(conn, "docs_meta")
    tag_cols = _table_columns(conn, "doc_tags")
    graph_edge_cols = _table_columns(conn, "graph_edges")
    has_graph_projection = (
        all(_table_exists(conn, table) for table in ("graph_nodes", "graph_edges", "graph_evidence"))
        and {"resolution_state", "review_state", "origins_json"} <= graph_edge_cols
    )
    return (
        not {"llm_processing_state", "base_fingerprint", "source_file_path", "markdown_links_json"} <= docs_cols
        or not {"namespace", "origin", "confidence"} <= tag_cols
        or not _table_exists(conn, "symbol_tags")
        or not _table_exists(conn, "doc_reference_deps")
        or not _table_exists(conn, "index_meta")
        or not has_graph_projection
    )


def prepare_index_db(root: Path, *, rebuild: bool = False) -> sqlite3.Connection:
    """Open index.sqlite for indexing, returning a connection with an active IMMEDIATE transaction."""
    db_path = index_db_file(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_exists = db_path.is_file()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if rebuild:
            for table in _INDEX_DATA_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            ensure_index_schema(conn, root)
            conn.execute("BEGIN IMMEDIATE")
        elif db_exists:
            _check_legacy_index_schema(conn)
            if _needs_index_migration(conn):
                conn.execute("BEGIN IMMEDIATE")
                migrate_index_db_in_tx(conn, root)
                conn.commit()
                ensure_index_schema(conn, root)
            conn.execute("BEGIN IMMEDIATE")
        else:
            ensure_index_schema(conn, root)
            conn.execute("BEGIN IMMEDIATE")
        return conn
    except Exception:
        conn.close()
        raise


def open_index_db(
    root: Path,
    *,
    create: bool = False,
    check_rebuild_state: bool = False,
    read_only: bool = False,
) -> tuple[sqlite3.Connection, int | None]:
    """Open the index, applying schema migrations only on writable connections."""
    db_path = index_db_file(root)
    if not create and not db_path.is_file():
        raise KBError(
            code="INDEX_NOT_READY",
            message="Index database not found. Run 'kb-cli index' or 'kb-cli pipeline run' first.",
            exit_code=EXIT_ERROR,
        )
    if create:
        db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = (
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        if read_only else sqlite3.connect(str(db_path))
    )
    conn.row_factory = sqlite3.Row
    try:
        if create:
            ensure_index_schema(conn, root)
        else:
            _check_legacy_index_schema(conn)
            if _needs_index_migration(conn):
                if read_only:
                    raise KBError(
                        code="INDEX_NOT_READY",
                        message="Index database needs a schema update. Run 'kb-cli index' first.",
                    )
                conn.execute("BEGIN IMMEDIATE")
                migrate_index_db_in_tx(conn, root)
                ensure_index_schema(conn, root)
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
