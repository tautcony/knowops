"""Process-tree shutdown for extraction subprocesses."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path


def terminate_process_tree(process: subprocess.Popen[str]) -> None:
    """Stop a subprocess and its descendants on the current platform."""
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            killed = subprocess.run(
                [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            if killed.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
