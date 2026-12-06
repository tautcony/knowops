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
    strip_extraction_section,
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


def migrate_index_db_in_tx(
    conn: sqlite3.Connection,
    root: Path,
    *,
    graph_projection_missing: bool = False,
) -> None:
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
    if ensure_column(conn, "doc_relations", "origin", "TEXT NOT NULL DEFAULT 'metadata'"):
        conn.execute("UPDATE doc_relations SET status = 'resolved', origin = 'markdown' WHERE status = 'linked'")
    ensure_column(conn, "docs_meta", "source_file_path", "TEXT")
    ensure_column(conn, "docs_meta", "markdown_links_json", "TEXT NOT NULL DEFAULT '[]'")

    # Reset old versioned graph tables if they use the superseded publication schema.
    graph_edge_cols = {r[1] for r in conn.execute("PRAGMA table_info(graph_edges)").fetchall()}
    graph_schema_reset = graph_projection_missing
    if graph_edge_cols and not {"resolution_state", "review_state", "origins_json"} <= graph_edge_cols:
        conn.execute("DROP TABLE IF EXISTS graph_evidence")
        conn.execute("DROP TABLE IF EXISTS graph_edges")
        conn.execute("DROP TABLE IF EXISTS graph_nodes")
        ensure_index_schema(conn, root)
        graph_schema_reset = True

    projection_state = conn.execute(
        "SELECT value FROM index_meta WHERE key = 'graph_projection_state'"
    ).fetchone()
    graph_tables_exist = all(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
        for table in ("graph_nodes", "graph_edges", "graph_evidence")
    )
    if graph_schema_reset or (
        projection_state is None
        and graph_tables_exist
        and conn.execute("SELECT 1 FROM doc_relations LIMIT 1").fetchone()
        and not conn.execute("SELECT 1 FROM graph_edges LIMIT 1").fetchone()
    ):
        conn.execute(
            "INSERT OR REPLACE INTO index_meta(key, value) VALUES('graph_projection_state', 'pending')"
        )

    # Extraction reference projection: base fingerprints plus reverse dependency edges.
    if ensure_column(conn, "docs_meta", "base_fingerprint", "TEXT"):
        rows = conn.execute("SELECT doc_id, path FROM docs_meta").fetchall()
        for did, rel_path in rows:
            meta_path = root / rel_path / "doc.meta.json"
            md_path = root / rel_path / "doc.md"
            if not meta_path.is_file() or not md_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                base_md, _inline = strip_extraction_section(md_path.read_text(encoding="utf-8"))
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

    # Tags: ALTER TABLE must run before any index on the new columns is created.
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


def ensure_index_schema(conn: sqlite3.Connection, root: Path) -> None:
    """Ensure base index DDL is applied."""
    conn.executescript(load_index_schema_sql(root))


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
            # Fast-path check: only run DDL/migrations if any expected column/table is missing
            docs_cols = {r[1] for r in conn.execute("PRAGMA table_info(docs_meta)").fetchall()}
            rel_cols = {r[1] for r in conn.execute("PRAGMA table_info(doc_relations)").fetchall()}
            tag_cols = {r[1] for r in conn.execute("PRAGMA table_info(doc_tags)").fetchall()}
            has_symbol_tags = (
                conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'symbol_tags'").fetchone()
                is not None
            )
            has_reference_deps = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'doc_reference_deps'"
                ).fetchone()
                is not None
            )
            graph_edge_cols = {r[1] for r in conn.execute("PRAGMA table_info(graph_edges)").fetchall()}
            has_graph_projection = (
                all(
                    conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                    is not None
                    for table in ("graph_nodes", "graph_edges", "graph_evidence")
                )
                and {"resolution_state", "review_state", "origins_json"} <= graph_edge_cols
            )
            if (
                "llm_processing_state" not in docs_cols
                or "base_fingerprint" not in docs_cols
                or not {"status", "origin"} <= rel_cols
                or not {"namespace", "origin", "confidence"} <= tag_cols
                or not has_symbol_tags
                or not has_reference_deps
                or not has_graph_projection
            ):
                if read_only:
                    raise KBError(
                        code="INDEX_NOT_READY",
                        message="Index database needs a schema update. Run 'kb-cli index' first.",
                    )
                ensure_index_schema(conn, root)
                conn.execute("BEGIN IMMEDIATE")
                migrate_index_db_in_tx(conn, root, graph_projection_missing=not has_graph_projection)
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
