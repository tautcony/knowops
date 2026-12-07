"""Run kb-cli from a portable release."""

from __future__ import annotations

import os
from pathlib import Path

from kb_cli.cli import app

if __name__ == "__main__":
    os.environ["PATH"] = str(Path(__file__).resolve().parent / "bin") + os.pathsep + os.environ.get("PATH", "")
    os.environ["PYTHONUTF8"] = "1"
    app()
