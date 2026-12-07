"""Programmatic Alembic migration runner for index and jobs databases."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Connection


def _migrations_dir(kind: str) -> Path:
    return Path(__file__).resolve().parent.parent / "migrations" / kind


def _alembic_config(kind: str, connection: Connection) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(_migrations_dir(kind)))
    safe_url = connection.engine.url.render_as_string(hide_password=False).replace("%", "%%")
    cfg.set_main_option("sqlalchemy.url", safe_url)
    cfg.attributes["connection"] = connection
    return cfg


def upgrade_index_schema(connection: Connection, revision: str = "head") -> None:
    """Run Alembic upgrade on an open index database connection."""
    command.upgrade(_alembic_config("index", connection), revision)


def stamp_index_schema(connection: Connection, revision: str = "head") -> None:
    """Stamp an existing pre-Alembic index database with the given revision."""
    command.stamp(_alembic_config("index", connection), revision)


def upgrade_jobs_schema(connection: Connection, revision: str = "head") -> None:
    """Run Alembic upgrade on an open jobs database connection."""
    command.upgrade(_alembic_config("jobs", connection), revision)


def stamp_jobs_schema(connection: Connection, revision: str = "head") -> None:
    """Stamp an existing pre-Alembic jobs database with the given revision."""
    command.stamp(_alembic_config("jobs", connection), revision)
