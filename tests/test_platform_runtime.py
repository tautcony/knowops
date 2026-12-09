from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kb_cli.core.extraction.agent_adapter import AgentExecutionError, run_subprocess_with_heartbeat
from kb_cli.core.extraction.queue import _is_local_pid_alive
from kb_cli.core.lock import workspace_lock


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 8
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists(), f"Child process failed to create {path}"


def test_workspace_lock_allows_concurrent_readers_and_blocks_writers(tmp_path: Path) -> None:
    code = """
import sys
from pathlib import Path
from kb_cli.core.lock import workspace_lock
root, mode = Path(sys.argv[1]), sys.argv[2]
(root / f"{mode}-waiting").touch()
with workspace_lock(root, exclusive=mode == "writer"):
    (root / f"{mode}-acquired").touch()
"""
    writer = None
    try:
        with workspace_lock(tmp_path, exclusive=False):
            subprocess.run([sys.executable, "-c", code, str(tmp_path), "reader"], check=True, timeout=8)
            assert (tmp_path / "reader-acquired").is_file()
            writer = subprocess.Popen([sys.executable, "-c", code, str(tmp_path), "writer"])
            _wait_for(tmp_path / "writer-waiting")
            with pytest.raises(subprocess.TimeoutExpired):
                writer.wait(timeout=0.2)
            assert not (tmp_path / "writer-acquired").exists()
        assert writer.wait(timeout=8) == 0
        assert (tmp_path / "writer-acquired").is_file()
    finally:
        if writer is not None and writer.poll() is None:
            writer.kill()
            writer.wait()


def test_extraction_timeout_terminates_child_processes(tmp_path: Path) -> None:
    child = """
import time
from pathlib import Path
from kb_cli.core.lock import workspace_lock
with workspace_lock(Path.cwd(), exclusive=True):
    Path("child-ready").touch()
    time.sleep(10)
"""
    parent = f"""
import subprocess, sys
child = subprocess.Popen([sys.executable, '-c', {child!r}])
child.wait()
"""
    with pytest.raises(AgentExecutionError, match="process tree terminated"):
        run_subprocess_with_heartbeat(
            [sys.executable, "-c", parent], cwd=tmp_path, env=dict(os.environ), timeout_sec=0.5,
        )
    assert (tmp_path / "child-ready").exists()
    probe = "from pathlib import Path; from kb_cli.core.lock import workspace_lock\nwith workspace_lock(Path.cwd()): pass"
    subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, check=True, timeout=8)


def test_local_pid_probe_does_not_signal_the_process() -> None:
    """Probing a live PID must not deliver Ctrl+C, which is what signal 0 means on Windows."""
    assert _is_local_pid_alive(os.getpid()) is True
    assert _is_local_pid_alive(999_999) is False
