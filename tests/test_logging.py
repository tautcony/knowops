from __future__ import annotations

import logging
from pathlib import Path

import pytest

from kb_cli.core.logging import log_file_path, setup_logging


@pytest.fixture(autouse=True)
def _restore_logging() -> None:
    yield
    setup_logging(None)


def test_setup_logging_writes_workspace_file(tmp_path: Path) -> None:
    path = setup_logging(tmp_path, verbose=True)
    assert path == log_file_path(tmp_path)
    logging.getLogger("kb_cli.test").warning("boom in web")
    assert "boom in web" in path.read_text(encoding="utf-8")


def test_setup_logging_keeps_info_in_file_without_verbose(tmp_path: Path) -> None:
    path = setup_logging(tmp_path, verbose=False)
    logging.getLogger("kb_cli.test").info("started quietly")
    assert "started quietly" in path.read_text(encoding="utf-8")


def test_setup_logging_is_idempotent(tmp_path: Path) -> None:
    setup_logging(tmp_path, verbose=True)
    setup_logging(tmp_path, verbose=True)
    ours = [item for item in logging.getLogger().handlers if getattr(item, "_kb_cli", False)]
    assert len(ours) == 2


def test_setup_logging_without_workspace_only_uses_stderr() -> None:
    assert setup_logging(None, verbose=True) is None


def test_uvicorn_records_reach_the_workspace_file(tmp_path: Path) -> None:
    """uvicorn's own loggers must not keep startup/shutdown out of the file."""
    path = setup_logging(tmp_path)
    logging.getLogger("uvicorn.error").info("Started server process [4242]")
    assert "Started server process" in path.read_text(encoding="utf-8")
