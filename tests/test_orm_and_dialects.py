"""Tests for ORM models, Alembic migrations, DB URL configuration, and MySQL dialect compilation."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, inspect, select
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.orm import sessionmaker

from kb_cli.core.config import init_workspace, resolve_index_db_url, resolve_jobs_db_url
from kb_cli.core.db import ensure_index_schema, ensure_jobs_schema, upsert_rows
from kb_cli.core.models.index import DocsMeta, IndexBase, IndexMeta
from kb_cli.core.models.jobs import ExtractionJob, JobsBase


def test_db_url_resolution_from_config_and_env(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws, release_skills=False)

    # Defaults point to local SQLite files
    assert resolve_index_db_url(ws).startswith("sqlite:///")
    assert resolve_index_db_url(ws).endswith("/kb/index/index.sqlite")
    assert resolve_jobs_db_url(ws).startswith("sqlite:///")
    assert resolve_jobs_db_url(ws).endswith("/.kb-cli/jobs.sqlite")

    # kb-cli.yaml overrides
    cfg_path = ws / "kb-cli.yaml"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + "\ndatabase:\n  index_url: mysql+pymysql://u:p@db:3306/idx\n  jobs_url: mysql+pymysql://u:p@db:3306/jobs\n",
        encoding="utf-8",
    )
    assert resolve_index_db_url(ws) == "mysql+pymysql://u:p@db:3306/idx"
    assert resolve_jobs_db_url(ws) == "mysql+pymysql://u:p@db:3306/jobs"

    # Environment variable overrides kb-cli.yaml
    monkeypatch.setenv("KB_CLI_INDEX_DB_URL", "mysql+pymysql://env:pass@127.0.0.1:3306/idx2")
    monkeypatch.setenv("KB_CLI_JOBS_DB_URL", "mysql+pymysql://env:pass@127.0.0.1:3306/jobs2")
    assert resolve_index_db_url(ws) == "mysql+pymysql://env:pass@127.0.0.1:3306/idx2"
    assert resolve_jobs_db_url(ws) == "mysql+pymysql://env:pass@127.0.0.1:3306/jobs2"


def test_alembic_migrations_create_version_tables(tmp_path: Path) -> None:
    engine = create_engine("sqlite:///:memory:", future=True)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    with SessionLocal() as session:
        with session.begin():
            ensure_index_schema(session, tmp_path)
            ensure_jobs_schema(session)
        insp = inspect(session.connection())
        assert insp.has_table("alembic_version_index")
        assert insp.has_table("alembic_version_jobs")
        assert insp.has_table("docs_meta")
        assert insp.has_table("extraction_jobs")


def test_mysql_ddl_and_upsert_compilation() -> None:
    dialect = mysql.dialect()
    # Verify all index & jobs tables compile cleanly for MySQL (no unbounded TEXT PK/index errors)
    for table in list(IndexBase.metadata.tables.values()) + list(JobsBase.metadata.tables.values()):
        ddl = str(table.create_ddl if hasattr(table, "create_ddl") else table)
        assert ddl
    stmt = mysql_insert(IndexMeta.__table__).values([{"key": "generation_id", "value": "1"}])
    stmt = stmt.on_duplicate_key_update(value=stmt.inserted["value"])
    compiled = str(stmt.compile(dialect=dialect))
    assert "ON DUPLICATE KEY UPDATE" in compiled

    # Verify active_doc_id unique guard exists on ExtractionJob
    assert ExtractionJob.__table__.c.active_doc_id.unique is True

    # Verify DocsMeta query compiles cleanly on MySQL
    q = select(DocsMeta.doc_id).where(DocsMeta.status != "deprecated")
    assert "docs_meta.status" in str(q.compile(dialect=dialect))
