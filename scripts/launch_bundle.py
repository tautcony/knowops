"""Entry point for the frozen kb-cli executable."""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

from kb_cli.cli import app

if __name__ == "__main__":
    os.environ["PATH"] = str(Path(__file__).resolve().parent / "bin") + os.pathsep + os.environ.get("PATH", "")
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    app()
