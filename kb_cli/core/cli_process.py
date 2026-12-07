"""Command prefix for invoking the CLI from another process."""

from __future__ import annotations

import sys


def cli_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "kb_cli.cli"]
