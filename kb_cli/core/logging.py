"""Logging configuration shared by long-running CLI commands."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_DIR = Path(".kb-cli") / "logs"
LOG_NAME = "kb-cli.log"
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def log_file_path(workspace: Path) -> Path:
    """Return the log file path used for a workspace."""
    return workspace / LOG_DIR / LOG_NAME


def setup_logging(workspace: Path | None, *, verbose: bool = False) -> Path | None:
    """Send logs to stderr and, when writable, to <workspace>/.kb-cli/logs/kb-cli.log.

    Called more than once it replaces the handlers it installed before, so a command and
    a test can both set it up without duplicating output. The file keeps INFO records even
    without ``verbose`` because a crash that leaves no trace on the console is exactly what
    the file is for.
    """
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    # Connection-level chatter from migrations would bury the lines we actually need.
    logging.getLogger("alembic").setLevel(logging.WARNING)
    for handler in [item for item in root.handlers if getattr(item, "_kb_cli", False)]:
        root.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(FORMAT)
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.WARNING)
    console.setFormatter(formatter)
    console._kb_cli = True  # type: ignore[attr-defined]
    root.addHandler(console)

    if workspace is None:
        return None
    path = log_file_path(workspace)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    except OSError:
        return None
    file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    file_handler.setFormatter(formatter)
    file_handler._kb_cli = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)
    return path
