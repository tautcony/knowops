"""Unified SQLAlchemy database engine, session, upsert, and migration helpers."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Iterator, Sequence

from sqlalchemy import Engine, bindparam, create_engine, event, inspect, select, text
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from kb_cli.core.config import resolve_index_db_url
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.extraction.state import (
    compute_base_fingerprint,
    compute_llm_processing_state,
)
from kb_cli.core.migrations import (
    stamp_index_schema,
    stamp_jobs_schema,
    upgrade_index_schema,
    upgrade_jobs_schema,
)
from kb_cli.core.models.index import IndexBase, IndexMeta

# SQLite caps the bound parameters of one statement (32766 on common builds).
SQL_BATCH_SIZE = 500

_ENGINE_LOCK = threading.Lock()
_ENGINE_CACHE: dict[tuple[str, bool], Engine] = {}


def index_db_file(root: Path) -> Path:
    from kb_cli.core.paths import index_db_path

    return index_db_path(root)


def is_sqlite_url(url: str) -> bool:
    return url.startswith("sqlite:")


def _sqlite_path_from_url(url: str) -> Path | None:
    if not is_sqlite_url(url) or ":memory:" in url:
        return None
    from sqlalchemy.engine import make_url

    db = make_url(url).database
    return Path(db) if db else None


def chunked(values: Sequence[Any], size: int = SQL_BATCH_SIZE) -> Iterator[Sequence[Any]]:
    """Split values for IN (...) lists so a large result never exceeds the variable limit."""
    for start in range(0, len(values), size):
        yield values[start : start + size]


def create_db_engine(url: str, *, read_only: bool = False) -> Engine:
    """Create a configured SQLAlchemy Engine for SQLite or server-backed DBs."""
    if is_sqlite_url(url):
        if read_only and ":memory:" not in url:
            db_path = _sqlite_path_from_url(url)
            if db_path is not None:
                import sqlite3

                uri = f"{db_path.resolve().as_uri()}?mode=ro"
                engine = create_engine(
                    "sqlite://",
                    creator=lambda: sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False),
                    poolclass=NullPool,
                    future=True,
                )
            else:
                engine = create_engine(url, connect_args={"timeout": 30.0}, poolclass=NullPool, future=True)
        else:
            engine = create_engine(
                url,
                connect_args={"timeout": 30.0, "check_same_thread": False},
                poolclass=NullPool,
                future=True,
            )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: Any, _conn_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            try:
                if not read_only:
                    cursor.execute("PRAGMA journal_mode = WAL")
                    cursor.execute("PRAGMA synchronous = NORMAL")
                cursor.execute("PRAGMA foreign_keys = ON")
                cursor.execute("PRAGMA busy_timeout = 30000")
            finally:
                cursor.close()

        return engine

    return create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=3600,
        future=True,
    )


def get_engine(url: str, *, read_only: bool = False) -> Engine:
    """Return a cached Engine for `(url, read_only)`."""
    key = (url, read_only)
    with _ENGINE_LOCK:
        engine = _ENGINE_CACHE.get(key)
        if engine is None:
            engine = create_db_engine(url, read_only=read_only)
            _ENGINE_CACHE[key] = engine
        return engine


def dispose_engines() -> None:
    """Dispose all cached SQLAlchemy engines."""
    with _ENGINE_LOCK:
        for engine in _ENGINE_CACHE.values():
            engine.dispose()
        _ENGINE_CACHE.clear()


def open_session(url: str, *, read_only: bool = False) -> Session:
    """Create a new SQLAlchemy Session bound to the engine for `url`."""
    engine = get_engine(url, read_only=read_only)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    return factory()


_UPSERT_STMT_LOCK = threading.Lock()
_UPSERT_STMT_CACHE: dict[tuple[int, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], Any] = {}


def _build_upsert_stmt(
    table: Any,
    dialect_name: str,
    cols: tuple[str, ...],
    conflict_cols: Sequence[str],
    update_cols: Sequence[str],
) -> Any | None:
    cache_key = (id(table), dialect_name, cols, tuple(conflict_cols), tuple(update_cols))
    with _UPSERT_STMT_LOCK:
        cached = _UPSERT_STMT_CACHE.get(cache_key)
        if cached is not None:
            return cached

    values_map = {col: bindparam(col) for col in cols}
    stmt: Any | None = None
    if dialect_name == "sqlite":
        s = sqlite_insert(table).values(values_map)
        if update_cols:
            stmt = s.on_conflict_do_update(
                index_elements=list(conflict_cols),
                set_={col: s.excluded[col] for col in update_cols},
            )
        else:
            stmt = s.on_conflict_do_nothing(index_elements=list(conflict_cols))
    elif dialect_name == "mysql":
        s = mysql_insert(table).values(values_map)
        if update_cols:
            stmt = s.on_duplicate_key_update(**{col: s.inserted[col] for col in update_cols})
        else:
            stmt = s.prefix_with("IGNORE")
    elif dialect_name == "postgresql":
        s = pg_insert(table).values(values_map)
        if update_cols:
            stmt = s.on_conflict_do_update(
                index_elements=list(conflict_cols),
                set_={col: s.excluded[col] for col in update_cols},
            )
        else:
            stmt = s.on_conflict_do_nothing(index_elements=list(conflict_cols))

    if stmt is not None:
        with _UPSERT_STMT_LOCK:
            _UPSERT_STMT_CACHE[cache_key] = stmt
    return stmt


def upsert_rows(
    session: Session,
    model: type[Any],
    rows: Sequence[dict[str, Any]],
    conflict_cols: Sequence[str],
    update_cols: Sequence[str] | None = None,
) -> None:
    """Dialect-agnostic bulk upsert for SQLite, MySQL, PostgreSQL, and fallback."""
    if not rows:
        return
    rows_list = list(rows)
    table = model.__table__
    dialect_name = session.bind.dialect.name if session.bind is not None else "sqlite"
    if update_cols is None:
        conflict_set = set(conflict_cols)
        update_cols = [col.name for col in table.columns if col.name not in conflict_set]

    first_keys = tuple(rows_list[0].keys())
    if dialect_name in ("sqlite", "mysql", "postgresql") and all(tuple(r.keys()) == first_keys for r in rows_list):
        stmt = _build_upsert_stmt(table, dialect_name, first_keys, conflict_cols, update_cols)
        if stmt is not None:
            session.execute(stmt, rows_list)
            return

    for batch in chunked(rows_list, SQL_BATCH_SIZE):
        if dialect_name == "sqlite":
            stmt = sqlite_insert(table).values(batch)
            if update_cols:
                stmt = stmt.on_conflict_do_update(
                    index_elements=list(conflict_cols),
                    set_={col: stmt.excluded[col] for col in update_cols},
                )
            else:
                stmt = stmt.on_conflict_do_nothing(index_elements=list(conflict_cols))
            session.execute(stmt)
        elif dialect_name == "mysql":
            stmt = mysql_insert(table).values(batch)
            if update_cols:
                stmt = stmt.on_duplicate_key_update(**{col: stmt.inserted[col] for col in update_cols})
            else:
                stmt = stmt.prefix_with("IGNORE")
            session.execute(stmt)
        elif dialect_name == "postgresql":
            stmt = pg_insert(table).values(batch)
            if update_cols:
                stmt = stmt.on_conflict_do_update(
                    index_elements=list(conflict_cols),
                    set_={col: stmt.excluded[col] for col in update_cols},
                )
            else:
                stmt = stmt.on_conflict_do_nothing(index_elements=list(conflict_cols))
            session.execute(stmt)
        else:
            for item in batch:
                session.merge(model(**item))


def insert_ignore_rows(
    session: Session,
    model: type[Any],
    rows: Sequence[dict[str, Any]],
    conflict_cols: Sequence[str],
) -> None:
    """Dialect-agnostic bulk INSERT IGNORE / ON CONFLICT DO NOTHING."""
    if not rows:
        return
    rows_list = list(rows)
    table = model.__table__
    dialect_name = session.bind.dialect.name if session.bind is not None else "sqlite"

    first_keys = tuple(rows_list[0].keys())
    if dialect_name in ("sqlite", "mysql", "postgresql") and all(tuple(r.keys()) == first_keys for r in rows_list):
        stmt = _build_upsert_stmt(table, dialect_name, first_keys, conflict_cols, ())
        if stmt is not None:
            session.execute(stmt, rows_list)
            return

    for batch in chunked(rows_list, SQL_BATCH_SIZE):
        if dialect_name == "sqlite":
            stmt = sqlite_insert(table).values(batch).on_conflict_do_nothing(index_elements=list(conflict_cols))
            session.execute(stmt)
        elif dialect_name == "mysql":
            stmt = mysql_insert(table).values(batch).prefix_with("IGNORE")
            session.execute(stmt)
        elif dialect_name == "postgresql":
            stmt = pg_insert(table).values(batch).on_conflict_do_nothing(index_elements=list(conflict_cols))
            session.execute(stmt)
        else:
            for item in batch:
                pk_filter = {col: item[col] for col in conflict_cols}
                exists = session.execute(select(model).filter_by(**pk_filter)).first()
                if exists is None:
                    session.add(model(**item))


def _table_exists(session: Session, table: str) -> bool:
    conn = session.connection()
    return inspect(conn).has_table(table)


def _table_columns(session: Session, table: str) -> set[str]:
    conn = session.connection()
    if not inspect(conn).has_table(table):
        return set()
    return {col["name"] for col in inspect(conn).get_columns(table)}


def _ensure_column_legacy(session: Session, table: str, column: str, definition: str) -> bool:
    cols = _table_columns(session, table)
    if column in cols:
        return False
    session.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {definition}"))
    return True


def _namespace_of(tag: str) -> str:
    prefix, sep, _value = tag.partition(":")
    if sep and prefix and prefix[0].islower() and all(ch.isalnum() or ch == "_" for ch in prefix):
        return prefix
    return "topic"


def _migrate_legacy_index_in_tx(session: Session, root: Path) -> None:
    """Upgrade pre-Alembic SQLite index databases before stamping Alembic head."""
    if _table_exists(session, "docs_meta"):
        _ensure_column_legacy(session, "docs_meta", "source_file_path", "TEXT")
        _ensure_column_legacy(session, "docs_meta", "markdown_links_json", "TEXT NOT NULL DEFAULT '[]'")

    if _table_exists(session, "doc_tags"):
        added_namespace = _ensure_column_legacy(session, "doc_tags", "namespace", "TEXT NOT NULL DEFAULT 'topic'")
        _ensure_column_legacy(session, "doc_tags", "origin", "TEXT NOT NULL DEFAULT 'rule'")
        _ensure_column_legacy(session, "doc_tags", "confidence", "REAL")
        if added_namespace:
            for did, tag, tag_lower in session.execute(
                text("SELECT doc_id, tag, tag_lower FROM doc_tags")
            ).fetchall():
                session.execute(
                    text("UPDATE doc_tags SET namespace = :ns WHERE doc_id = :did AND tag_lower = :tl"),
                    {"ns": _namespace_of(tag), "did": did, "tl": tag_lower},
                )
        session.execute(text("CREATE INDEX IF NOT EXISTS idx_doc_tags_namespace ON doc_tags(namespace)"))
        session.execute(text("CREATE INDEX IF NOT EXISTS idx_doc_tags_origin ON doc_tags(origin)"))

    for table, index_sql in (
        (
            "docs_meta",
            "CREATE INDEX IF NOT EXISTS idx_docs_graph_degree ON docs_meta(graph_degree DESC, updated_at DESC, doc_id)",
        ),
        (
            "code_symbols",
            "CREATE INDEX IF NOT EXISTS idx_code_symbols_graph_degree "
            "ON code_symbols(graph_degree DESC, qualified_name, symbol_id)",
        ),
    ):
        if _table_exists(session, table):
            _ensure_column_legacy(session, table, "graph_degree", "INTEGER NOT NULL DEFAULT 0")
            session.execute(text(index_sql))

    graph_edge_cols = _table_columns(session, "graph_edges")
    graph_tables_exist = all(_table_exists(session, t) for t in ("graph_nodes", "graph_edges", "graph_evidence"))
    graph_schema_reset = not graph_tables_exist
    if graph_edge_cols and not {"resolution_state", "review_state", "origins_json"} <= graph_edge_cols:
        session.execute(text("DROP TABLE IF EXISTS graph_evidence"))
        session.execute(text("DROP TABLE IF EXISTS graph_edges"))
        session.execute(text("DROP TABLE IF EXISTS graph_nodes"))
        graph_schema_reset = True

    if _table_exists(session, "docs_meta") and _ensure_column_legacy(session, "docs_meta", "base_fingerprint", "TEXT"):
        rows = session.execute(text("SELECT doc_id, path FROM docs_meta")).fetchall()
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
            session.execute(
                text("UPDATE docs_meta SET base_fingerprint = :fp WHERE doc_id = :did"),
                {"fp": fingerprint, "did": did},
            )

    IndexBase.metadata.create_all(bind=session.connection(), checkfirst=True)

    if _table_exists(session, "docs_meta") and _ensure_column_legacy(
        session, "docs_meta", "llm_processing_state", "TEXT NOT NULL DEFAULT 'not_processed'"
    ):
        rows = session.execute(text("SELECT doc_id, path FROM docs_meta")).fetchall()
        for did, rel_path in rows:
            meta_path = root / rel_path / "doc.meta.json"
            md_path = root / rel_path / "doc.md"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
                    state = compute_llm_processing_state(meta, md_text, doc_dir=root / rel_path, index_conn=session)
                except Exception:
                    state = "not_processed"
                session.execute(
                    text("UPDATE docs_meta SET llm_processing_state = :st WHERE doc_id = :did"),
                    {"st": state, "did": did},
                )

    if _table_exists(session, "index_meta"):
        projection_state = session.execute(
            select(IndexMeta.value).where(IndexMeta.key == "graph_projection_state")
        ).scalar_one_or_none()
        has_edges = session.execute(text("SELECT 1 FROM graph_edges LIMIT 1")).first() is not None
        if graph_schema_reset or (projection_state is None and graph_tables_exist and not has_edges):
            upsert_rows(
                session,
                IndexMeta,
                [{"key": "graph_projection_state", "value": "pending"}],
                conflict_cols=["key"],
            )


def ensure_index_schema(session: Session, root: Path | None = None) -> None:
    """Ensure base index schema is applied via Alembic."""
    conn = session.connection()
    if inspect(conn).has_table("alembic_version_index"):
        upgrade_index_schema(conn)
        return
    if inspect(conn).has_table("docs_meta"):
        if root is not None:
            _migrate_legacy_index_in_tx(session, root)
        else:
            IndexBase.metadata.create_all(bind=conn, checkfirst=True)
        stamp_index_schema(conn, "head")
        return
    upgrade_index_schema(conn)


def ensure_jobs_schema(session: Session) -> None:
    """Ensure jobs schema is up-to-date via Alembic (migrating legacy SQLite DBs if present)."""
    conn = session.connection()
    if inspect(conn).has_table("alembic_version_jobs"):
        upgrade_jobs_schema(conn)
        return

    if inspect(conn).has_table("extraction_jobs"):
        _ensure_column_legacy(session, "extraction_jobs", "mode", "TEXT NOT NULL DEFAULT 'submit'")
        _ensure_column_legacy(session, "extraction_jobs", "candidate_path", "TEXT")
        _ensure_column_legacy(session, "extraction_jobs", "model", "TEXT")
        _ensure_column_legacy(session, "extraction_jobs", "usage_json", "TEXT")
        if _ensure_column_legacy(session, "extraction_jobs", "active_doc_id", "TEXT"):
            session.execute(
                text(
                    "UPDATE extraction_jobs SET active_doc_id = doc_id "
                    "WHERE status IN ('queued', 'running', 'pending_merge')"
                )
            )
            session.execute(
                text("CREATE UNIQUE INDEX IF NOT EXISTS uq_extraction_jobs_active_doc ON extraction_jobs(active_doc_id)")
            )
        _ensure_column_legacy(session, "job_events", "payload_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column_legacy(session, "worker_heartbeats", "active_job_id", "TEXT")
        _ensure_column_legacy(session, "worker_heartbeats", "meta_json", "TEXT NOT NULL DEFAULT '{}'")
        from kb_cli.core.models.jobs import JobsBase

        JobsBase.metadata.create_all(bind=conn, checkfirst=True)
        stamp_jobs_schema(conn, "head")
        return

    upgrade_jobs_schema(conn)


def _check_legacy_index_schema(session: Session) -> None:
    """Reject legacy index schemas that require a full ``kb-cli index --rebuild``."""
    if _table_exists(session, "doc_relations"):
        raise KBError(
            code="INDEX_REBUILD_REQUIRED",
            message="Legacy index schema detected (contains deprecated 'doc_relations' table). Run 'kb-cli index --rebuild' to upgrade.",
            exit_code=EXIT_ERROR,
        )
    docs_cols = _table_columns(session, "docs_meta")
    tag_cols = _table_columns(session, "doc_tags")
    if "tag_type" in docs_cols or "is_curated" in tag_cols:
        raise KBError(
            code="INDEX_REBUILD_REQUIRED",
            message="Legacy index schema detected (contains deprecated 'tag_type' or 'is_curated' column). Run 'kb-cli index --rebuild' to upgrade.",
            exit_code=EXIT_ERROR,
        )


def _needs_index_migration(session: Session) -> bool:
    """Fast-path check: return True when any expected table or column is missing."""
    if not _table_exists(session, "alembic_version_index"):
        return True
    docs_cols = _table_columns(session, "docs_meta")
    tag_cols = _table_columns(session, "doc_tags")
    graph_edge_cols = _table_columns(session, "graph_edges")
    has_graph_projection = (
        all(_table_exists(session, table) for table in ("graph_nodes", "graph_edges", "graph_evidence"))
        and {"resolution_state", "review_state", "origins_json"} <= graph_edge_cols
    )
    return (
        not {"llm_processing_state", "base_fingerprint", "source_file_path", "markdown_links_json", "graph_degree"}
        <= docs_cols
        or "graph_degree" not in _table_columns(session, "code_symbols")
        or not {"namespace", "origin", "confidence"} <= tag_cols
        or not _table_exists(session, "symbol_tags")
        or not _table_exists(session, "doc_reference_deps")
        or not _table_exists(session, "index_meta")
        or not has_graph_projection
    )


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


def prepare_index_db(root: Path, *, rebuild: bool = False) -> Session:
    """Open index DB for indexing, returning a Session with an active transaction."""
    url = resolve_index_db_url(root)
    db_path = _sqlite_path_from_url(url)
    if db_path is not None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_exists = db_path.is_file()
    else:
        db_exists = True

    session = open_session(url, read_only=False)
    try:
        with session.begin():
            if rebuild:
                for table in _INDEX_DATA_TABLES:
                    session.execute(text(f"DROP TABLE IF EXISTS {table}"))
                if _table_exists(session, "alembic_version_index"):
                    session.execute(text("DROP TABLE IF EXISTS alembic_version_index"))
                ensure_index_schema(session, root)
            elif db_exists:
                _check_legacy_index_schema(session)
                if _table_exists(session, "docs_meta"):
                    if _needs_index_migration(session):
                        _migrate_legacy_index_in_tx(session, root)
                        ensure_index_schema(session, root)
                        IndexBase.metadata.create_all(bind=session.connection(), checkfirst=True)
                else:
                    ensure_index_schema(session, root)
            else:
                ensure_index_schema(session, root)

        session.begin()
        return session
    except Exception:
        session.close()
        raise


def open_index_db(
    root: Path,
    *,
    create: bool = False,
    check_rebuild_state: bool = False,
    read_only: bool = False,
) -> tuple[Session, int | None]:
    """Open the index Session, applying schema migrations only on writable connections."""
    url = resolve_index_db_url(root)
    db_path = _sqlite_path_from_url(url)
    if db_path is not None:
        if not create and not db_path.is_file():
            raise KBError(
                code="INDEX_NOT_READY",
                message="Index database not found. Run 'kb-cli index' or 'kb-cli pipeline run' first.",
                exit_code=EXIT_ERROR,
            )
        if create:
            db_path.parent.mkdir(parents=True, exist_ok=True)

    session = open_session(url, read_only=read_only)
    try:
        if db_path is None and not create and not _table_exists(session, "index_meta"):
            raise KBError(
                code="INDEX_NOT_READY",
                message="Index database not found. Run 'kb-cli index' or 'kb-cli pipeline run' first.",
                exit_code=EXIT_ERROR,
            )

        if create:
            with session.begin():
                ensure_index_schema(session, root)
        else:
            _check_legacy_index_schema(session)
            if _needs_index_migration(session):
                if read_only:
                    raise KBError(
                        code="INDEX_NOT_READY",
                        message="Index database needs a schema update. Run 'kb-cli index' first.",
                    )
                if session.in_transaction():
                    session.rollback()
                with session.begin():
                    if _table_exists(session, "docs_meta"):
                        _migrate_legacy_index_in_tx(session, root)
                    ensure_index_schema(session, root)
                    IndexBase.metadata.create_all(bind=session.connection(), checkfirst=True)

        if check_rebuild_state:
            rebuild_state = session.execute(
                select(IndexMeta.value).where(IndexMeta.key == "rebuild_state")
            ).scalar_one_or_none()
            if rebuild_state == "in_progress":
                raise KBError(
                    code="INDEX_REBUILDING",
                    message="Index rebuild is currently in progress.",
                    exit_code=EXIT_ERROR,
                )

        gen_val = session.execute(
            select(IndexMeta.value).where(IndexMeta.key == "generation_id")
        ).scalar_one_or_none()
        gen_id = int(gen_val) if gen_val is not None else None
        return session, gen_id
    except Exception:
        session.close()
        raise
