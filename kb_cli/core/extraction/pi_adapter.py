"""Pi CLI Agent adapter with snapshot isolation, JSON event stream parsing, and process-tree timeout kill."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class PiExecutionError(RuntimeError):
    def __init__(self, code: str, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.transient = transient


@dataclass
class PiRunResult:
    candidate: dict[str, Any]
    events: list[dict[str, Any]]
    raw_stdout: str


def _extract_json_from_text(text: str) -> dict[str, Any] | None:
    """Extract candidate JSON object from raw text or ```json ... ``` fenced block."""
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and "items" in obj:
                return obj
        except Exception:
            pass
    for m in re.finditer(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL):
        try:
            obj = json.loads(m.group(1).strip())
            if isinstance(obj, dict) and "items" in obj:
                return obj
        except Exception:
            continue
    return None


def build_pi_prompt(snapshot_dir: Path, profile_prompt: str) -> str:
    manifest_path = snapshot_dir / "inputs" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    input_files = [it.get("file") for it in (manifest.get("inputs") or []) if it.get("file")]
    return (
        f"{profile_prompt}\n\n"
        f"Snapshot directory: {snapshot_dir}\n"
        f"Inputs manifest: inputs/manifest.json\n"
        f"Input files: {', '.join(input_files)}\n"
        "Return valid JSON with keys 'schema_version' and 'items' (each item having kind, title, content, evidences)."
    ).strip()


def run_pi_agent(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    timeout_sec: int = 1800,
    pi_bin: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> PiRunResult:
    """Invoke Pi CLI in isolated snapshot cwd, parse JSON event stream, and kill process tree on timeout."""
    resolved_bin = pi_bin or os.environ.get("KB_PI_BIN") or "pi"
    if not Path(resolved_bin).is_file() and shutil.which(resolved_bin) is None:
        raise PiExecutionError(
            "PI_BINARY_NOT_FOUND",
            f"Pi CLI binary '{resolved_bin}' not found in PATH.",
            transient=False,
        )

    cmd: list[str] = [resolved_bin, "-p", "--mode", "json", "--no-session", "--model", model]
    for sf in skill_files:
        cmd.extend(["--skill", str(sf)])
    full_prompt = build_pi_prompt(snapshot_dir, prompt)
    cmd.append(full_prompt)

    env = os.environ.copy()
    env["KB_EXTRACT_SNAPSHOT_DIR"] = str(snapshot_dir)
    env["PI_NO_PROJECT_CONFIG"] = "1"

    proc = subprocess.Popen(
        cmd,
        cwd=str(snapshot_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )

    events: list[dict[str, Any]] = []
    candidate: dict[str, Any] | None = None
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    def _read_stdout() -> None:
        nonlocal candidate
        if proc.stdout is None:
            return
        for line in proc.stdout:
            stdout_lines.append(line)
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except Exception:
                continue
            if isinstance(ev, dict):
                events.append(ev)
                if on_event is not None:
                    on_event(ev)
                if "items" in ev and "schema_version" in ev:
                    candidate = ev
                elif isinstance(ev.get("candidate"), dict) and "items" in ev["candidate"]:
                    candidate = ev["candidate"]
                elif ev.get("type") in ("message_end", "agent_end", "result"):
                    for key in ("content", "text", "output"):
                        val = ev.get(key)
                        if isinstance(val, str):
                            parsed = _extract_json_from_text(val)
                            if parsed is not None:
                                candidate = parsed
                    msg = ev.get("message")
                    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                        parsed = _extract_json_from_text(msg["content"])
                        if parsed is not None:
                            candidate = parsed

    def _read_stderr() -> None:
        if proc.stderr is None:
            return
        for line in proc.stderr:
            stderr_lines.append(line)

    stop_hb = threading.Event()

    def _heartbeat_loop() -> None:
        interval = max(0.1, float(heartbeat_interval_sec))
        while not stop_hb.wait(interval):
            if on_heartbeat is not None:
                try:
                    on_heartbeat()
                except Exception:
                    pass

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()
    t_hb: threading.Thread | None = None
    if on_heartbeat is not None:
        t_hb = threading.Thread(target=_heartbeat_loop, daemon=True)
        t_hb.start()

    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        stop_hb.set()
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if t_hb is not None:
            t_hb.join(timeout=1.0)
        raise PiExecutionError(
            "AGENT_TIMEOUT",
            f"Pi agent timed out after {timeout_sec}s; process tree terminated.",
            transient=True,
        )
    finally:
        stop_hb.set()

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    if t_hb is not None:
        t_hb.join(timeout=1.0)

    stdout_data = "".join(stdout_lines)
    stderr_data = "".join(stderr_lines)

    if proc.returncode != 0:
        err_msg = (stderr_data or stdout_data or f"Pi exited with code {proc.returncode}").strip()
        transient = proc.returncode in (75, 111) or "rate limit" in err_msg.lower() or "timeout" in err_msg.lower() or "temporar" in err_msg.lower()
        raise PiExecutionError("AGENT_FAILED", err_msg[:500], transient=transient)

    cand_file = snapshot_dir / "candidate.json"
    if candidate is None and cand_file.is_file():
        try:
            loaded = json.loads(cand_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                candidate = loaded
        except Exception:
            pass

    if candidate is None and stdout_data:
        candidate = _extract_json_from_text(stdout_data)

    if candidate is None:
        raise PiExecutionError(
            "INVALID_AGENT_OUTPUT",
            "Pi agent finished without producing valid candidate JSON.",
            transient=False,
        )

    return PiRunResult(candidate=candidate, events=events, raw_stdout=stdout_data or "")
