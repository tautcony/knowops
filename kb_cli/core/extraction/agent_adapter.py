"""Unified Agent execution adapter supporting ACP (default) and CLI agents (e.g. Pi CLI)."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from kb_cli.core.extraction.process import terminate_process_tree


class AgentExecutionError(RuntimeError):
    def __init__(self, code: str, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.transient = transient


@dataclass
class AgentRunResult:
    candidate: dict[str, Any]
    events: list[dict[str, Any]]
    raw_stdout: str


_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def extract_json_from_text(text: str) -> dict[str, Any] | None:
    """Extract candidate JSON object from raw text, fenced block, or prose-prefixed JSON."""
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
    decoder = json.JSONDecoder()
    pos = 0
    found: dict[str, Any] | None = None
    while True:
        idx = text.find("{", pos)
        if idx < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
            if isinstance(obj, dict) and "items" in obj:
                found = obj
            pos = max(end, idx + 1)
        except Exception:
            pos = idx + 1
    return found


def extract_text_from_content(content: Any) -> str:
    """Extract concatenated text from string or Agent/ACP content block list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif btype is None and isinstance(block.get("text"), str):
                    parts.append(block["text"])
        return "\n".join(parts)
    return ""


def extract_candidate_from_event(ev: dict[str, Any]) -> dict[str, Any] | None:
    if "items" in ev and "schema_version" in ev:
        return ev
    if isinstance(ev.get("candidate"), dict) and "items" in ev["candidate"]:
        return ev["candidate"]
    etype = ev.get("type")
    if etype in ("message_end", "turn_end", "agent_end", "result"):
        for key in ("content", "text", "output"):
            text_val = extract_text_from_content(ev.get(key))
            if text_val:
                parsed = extract_json_from_text(text_val)
                if parsed is not None:
                    return parsed
        msg = ev.get("message")
        if isinstance(msg, dict):
            text_val = extract_text_from_content(msg.get("content"))
            if text_val:
                parsed = extract_json_from_text(text_val)
                if parsed is not None:
                    return parsed
        messages = ev.get("messages")
        if isinstance(messages, list):
            for m in reversed(messages):
                if isinstance(m, dict) and m.get("role") == "assistant":
                    text_val = extract_text_from_content(m.get("content"))
                    if text_val:
                        parsed = extract_json_from_text(text_val)
                        if parsed is not None:
                            return parsed
    return None


def load_candidate_from_snapshot(snapshot_dir: Path) -> dict[str, Any] | None:
    for fname in ("candidate.json", "out.json", "output.json"):
        cand_file = snapshot_dir / fname
        if cand_file.is_file():
            try:
                loaded = json.loads(cand_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and "items" in loaded:
                    return loaded
            except Exception:
                pass
    return None


def build_extraction_prompt(snapshot_dir: Path, profile_prompt: str) -> str:
    manifest_path = snapshot_dir / "inputs" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    input_files = [it.get("file") for it in (manifest.get("inputs") or []) if it.get("file")]
    return (
        f"{profile_prompt}\n\n"
        f"Snapshot directory: {snapshot_dir}\n"
        f"Inputs manifest: {manifest_path}\n"
        f"Input files (relative to the snapshot directory): {', '.join(input_files)}\n"
        "Use only the task's snapshot inputs and supplied skills. Resolve their task-relative paths from the snapshot directory.\n"
        "Read the primary input and each listed reference together. Use the references to corroborate, "
        "qualify, or challenge findings, and cite the inputs that support each finding.\n"
        f"Write the final JSON to `{snapshot_dir / 'candidate.json'}` (or output valid JSON directly) "
        "with keys 'schema_version' and 'items' (each item having kind, title, content, evidences)."
    ).strip()


def resolve_agent_command(raw_cmd: str) -> tuple[list[str], str, dict[str, str]] | None:
    """Parse a binary path or multi-token command with optional leading ENV=VAL pairs.

    Example: 'CODEX_PATH=/path/to/codex npx -y @agentclientprotocol/codex-acp'
    Returns (argv_prefix, resolved_executable_path, env_overrides) or None if executable is not found.
    """
    text = raw_cmd.strip()
    if not text:
        return None
    if Path(text).is_file():
        resolved = str(Path(text).resolve())
        return [resolved], resolved, {}
    direct_which = shutil.which(text)
    if direct_which:
        return [direct_which if sys.platform == "win32" else text], direct_which, {}
    try:
        tokens = shlex.split(text)
    except ValueError:
        return None
    if not tokens:
        return None

    env_overrides: dict[str, str] = {}
    idx = 0
    while idx < len(tokens) - 1:
        m = _ENV_ASSIGN_RE.match(tokens[idx])
        if not m:
            break
        env_overrides[m.group(1)] = m.group(2)
        idx += 1

    cmd_tokens = tokens[idx:]
    exe = cmd_tokens[0]
    if Path(exe).is_file():
        resolved = str(Path(exe).resolve())
        return [resolved, *cmd_tokens[1:]], resolved, env_overrides
    exe_which = shutil.which(exe)
    if exe_which:
        return [exe_which if sys.platform == "win32" else exe, *cmd_tokens[1:]], exe_which, env_overrides
    return None


@dataclass
class SubprocessResult:
    returncode: int
    stdout: str
    stderr: str


def run_subprocess_with_heartbeat(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int = 1800,
    on_stdout_line: Callable[[str], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
    timeout_message: str = "Subprocess timed out; process tree terminated.",
) -> SubprocessResult:
    """Run a subprocess in a new session, streaming stdout/stderr and firing heartbeats."""
    if sys.platform == "win32" and Path(cmd[0]).suffix.lower() in {".bat", ".cmd"}:
        raise AgentExecutionError(
            "AGENT_FAILED",
            "Windows agents that take prompts as arguments require an executable. "
            "For a Node.js agent, configure node.exe with its JavaScript entry point.",
        )
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=sys.platform != "win32",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
    )
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    def _read_stdout() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            stdout_lines.append(line)
            if on_stdout_line is not None:
                on_stdout_line(line)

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
        terminate_process_tree(proc)
        proc.wait()
        stop_hb.set()
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if t_hb is not None:
            t_hb.join(timeout=1.0)
        raise AgentExecutionError("AGENT_TIMEOUT", timeout_message, transient=True)
    except KeyboardInterrupt:
        terminate_process_tree(proc)
        proc.wait()
        raise
    finally:
        stop_hb.set()

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    if t_hb is not None:
        t_hb.join(timeout=1.0)

    return SubprocessResult(
        returncode=proc.returncode,
        stdout="".join(stdout_lines),
        stderr="".join(stderr_lines),
    )


def run_with_repair_loop(
    initial_run: Callable[[], AgentRunResult],
    *,
    validate_fn: Callable[[dict[str, Any]], None] | None,
    max_repair_turns: int,
    repair_run: Callable[[AgentRunResult, str, int, int], AgentRunResult],
    on_event: Callable[[dict[str, Any]], None] | None = None,
    repair_label: str = "repair",
) -> AgentRunResult:
    """Run an agent once and retry with repair prompts while validation fails."""
    res = initial_run()
    if validate_fn is None:
        return res

    total_turns = max(0, int(max_repair_turns))
    repairs_left = total_turns
    repair_attempt = 0
    while True:
        try:
            validate_fn(res.candidate)
            return res
        except Exception as exc:
            if repairs_left <= 0:
                raise
            repair_attempt += 1
            repairs_left -= 1
            err_msg = str(getattr(exc, "message", None) or exc)
            if on_event is not None:
                on_event(
                    {
                        "type": "repair_requested",
                        "attempt": repair_attempt,
                        "max_attempts": total_turns,
                        "message": f"Validation failed ({err_msg[:220]}); requesting {repair_label} ({repair_attempt}/{total_turns}).",
                    }
                )
            res = repair_run(res, err_msg, repair_attempt, total_turns)


def build_pi_cli_command(
    *,
    resolved_bin: str | list[str],
    model: str,
    skill_files: list[Path],
    full_prompt: str,
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    tools: str = "",
    no_tools: bool = False,
) -> list[str]:
    """Build Pi CLI command list with optional provider, thinking, tools, system prompt, and skills."""
    prefix = [resolved_bin] if isinstance(resolved_bin, str) else list(resolved_bin)
    cmd: list[str] = [*prefix, "-p", "--mode", "json", "--no-session"]
    if provider.strip():
        cmd.extend(["--provider", provider.strip()])
    cmd.extend(["--model", model])
    if thinking.strip():
        cmd.extend(["--thinking", thinking.strip()])
    if no_tools:
        cmd.append("--no-tools")
    elif tools.strip():
        cmd.extend(["--tools", tools.strip()])
    if system_prompt.strip():
        cmd.extend(["--append-system-prompt", system_prompt.strip()])
    for sf in skill_files:
        cmd.extend(["--skill", str(sf)])
    cmd.append(full_prompt)
    return cmd


def run_pi_cli_agent(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    cwd: Path | None = None,
    timeout_sec: int = 1800,
    agent_bin: str | None = None,
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    tools: str = "",
    validate_fn: Callable[[dict[str, Any]], None] | None = None,
    max_repair_turns: int = 2,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> AgentRunResult:
    """Invoke Pi CLI with optional validation repair turns."""
    snapshot_dir = snapshot_dir.resolve()
    working_dir = cwd.resolve() if cwd is not None else snapshot_dir

    def _run_once(full_prompt: str) -> AgentRunResult:
        return _run_pi_cli_once(
            snapshot_dir=snapshot_dir,
            cwd=working_dir,
            model=model,
            full_prompt=full_prompt,
            skill_files=skill_files,
            timeout_sec=timeout_sec,
            agent_bin=agent_bin,
            provider=provider,
            thinking=thinking,
            system_prompt=system_prompt,
            tools=tools,
            on_event=on_event,
            on_heartbeat=on_heartbeat,
            heartbeat_interval_sec=heartbeat_interval_sec,
        )

    def _repair(prev_res: AgentRunResult, err_msg: str, attempt: int, total: int) -> AgentRunResult:
        repair_prompt = (
            f"Validation failed (repair attempt {attempt}/{total}):\n"
            f"{err_msg}\n\n"
            f"Previous candidate JSON:\n```json\n{json.dumps(prev_res.candidate, ensure_ascii=False, indent=2)[:12000]}\n```\n\n"
            "Please inspect the exact line numbers in the snapshot inputs, "
            "fix the failing items/evidences so every `quote` matches `start_line..end_line` verbatim, "
            "and output the complete corrected JSON."
        )
        return _run_once(build_extraction_prompt(snapshot_dir, repair_prompt))

    return run_with_repair_loop(
        lambda: _run_once(build_extraction_prompt(snapshot_dir, prompt)),
        validate_fn=validate_fn,
        max_repair_turns=max_repair_turns,
        repair_run=_repair,
        on_event=on_event,
    )


def _run_pi_cli_once(
    *,
    snapshot_dir: Path,
    cwd: Path,
    model: str,
    full_prompt: str,
    skill_files: list[Path],
    timeout_sec: int = 1800,
    agent_bin: str | None = None,
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    tools: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> AgentRunResult:
    """Invoke Pi CLI once."""
    raw_bin = agent_bin or os.environ.get("KB_PI_BIN") or "pi"
    resolved = resolve_agent_command(raw_bin)
    if resolved is None:
        raise AgentExecutionError(
            "PI_BINARY_NOT_FOUND",
            f"Pi CLI binary '{raw_bin}' not found in PATH.",
            transient=False,
        )
    pi_cmd, _, pi_env_overrides = resolved

    cmd = build_pi_cli_command(
        resolved_bin=pi_cmd,
        model=model,
        skill_files=skill_files,
        full_prompt=full_prompt,
        provider=provider,
        thinking=thinking,
        system_prompt=system_prompt,
        tools=tools,
    )

    env = os.environ.copy()
    env.update(pi_env_overrides)
    env["KB_EXTRACT_SNAPSHOT_DIR"] = str(snapshot_dir)
    env["PI_NO_PROJECT_CONFIG"] = "1"

    events: list[dict[str, Any]] = []
    candidate: dict[str, Any] | None = None

    def _on_stdout_line(line: str) -> None:
        nonlocal candidate
        s = line.strip()
        if not s:
            return
        try:
            ev = json.loads(s)
        except Exception:
            return
        if isinstance(ev, dict):
            events.append(ev)
            if on_event is not None:
                on_event(ev)
            found = extract_candidate_from_event(ev)
            if found is not None:
                candidate = found

    sub_res = run_subprocess_with_heartbeat(
        cmd,
        cwd=cwd,
        env=env,
        timeout_sec=timeout_sec,
        on_stdout_line=_on_stdout_line,
        on_heartbeat=on_heartbeat,
        heartbeat_interval_sec=heartbeat_interval_sec,
        timeout_message=f"Pi CLI timed out after {timeout_sec}s; process tree terminated.",
    )
    stdout_data = sub_res.stdout
    stderr_data = sub_res.stderr

    if sub_res.returncode != 0:
        err_msg = (stderr_data or stdout_data or f"Pi exited with code {sub_res.returncode}").strip()
        transient = (
            sub_res.returncode in (75, 111)
            or "rate limit" in err_msg.lower()
            or "timeout" in err_msg.lower()
            or "temporar" in err_msg.lower()
        )
        raise AgentExecutionError("AGENT_FAILED", err_msg[:500], transient=transient)

    if candidate is None:
        candidate = load_candidate_from_snapshot(snapshot_dir)

    if candidate is None and stdout_data:
        candidate = extract_json_from_text(stdout_data)

    if candidate is None:
        raise AgentExecutionError(
            "INVALID_AGENT_OUTPUT",
            "Pi CLI finished without producing valid candidate JSON.",
            transient=False,
        )

    return AgentRunResult(candidate=candidate, events=events, raw_stdout=stdout_data or "")


SUPPORTED_AGENTS: tuple[str, ...] = ("acp", "pi", "icode")


def run_agent(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    cwd: Path | None = None,
    timeout_sec: int = 1800,
    agent_bin: str | None = None,
    agent: str = "acp",
    agent_profile: str = "",
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    tools: str = "",
    validate_fn: Callable[[dict[str, Any]], None] | None = None,
    max_repair_turns: int = 2,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> AgentRunResult:
    """Run an extraction agent ('acp' by default, or a CLI adapter such as 'pi' / 'icode')."""
    kind = agent.strip().lower() or "acp"
    if kind == "acp":
        from kb_cli.core.extraction.acp_client import run_acp_session

        return run_acp_session(
            snapshot_dir=snapshot_dir,
            cwd=cwd,
            model=model,
            prompt=prompt,
            skill_files=skill_files,
            timeout_sec=timeout_sec,
            acp_bin=agent_bin,
            provider=provider,
            thinking=thinking,
            system_prompt=system_prompt,
            validate_fn=validate_fn,
            max_repair_turns=max_repair_turns,
            on_event=on_event,
            on_heartbeat=on_heartbeat,
            heartbeat_interval_sec=heartbeat_interval_sec,
        )
    if kind == "pi":
        return run_pi_cli_agent(
            snapshot_dir=snapshot_dir,
            cwd=cwd,
            model=model,
            prompt=prompt,
            skill_files=skill_files,
            timeout_sec=timeout_sec,
            agent_bin=agent_bin,
            provider=provider,
            thinking=thinking,
            system_prompt=system_prompt,
            tools=tools,
            validate_fn=validate_fn,
            max_repair_turns=max_repair_turns,
            on_event=on_event,
            on_heartbeat=on_heartbeat,
            heartbeat_interval_sec=heartbeat_interval_sec,
        )
    if kind == "icode":
        from kb_cli.core.extraction.icode_adapter import run_icode_cli_agent

        return run_icode_cli_agent(
            snapshot_dir=snapshot_dir,
            cwd=cwd,
            model=model,
            prompt=prompt,
            skill_files=skill_files,
            timeout_sec=timeout_sec,
            agent_bin=agent_bin,
            agent_profile=agent_profile,
            provider=provider,
            thinking=thinking,
            system_prompt=system_prompt,
            tools=tools,
            validate_fn=validate_fn,
            max_repair_turns=max_repair_turns,
            on_event=on_event,
            on_heartbeat=on_heartbeat,
            heartbeat_interval_sec=heartbeat_interval_sec,
        )
    raise AgentExecutionError(
        "UNSUPPORTED_AGENT",
        f"Unsupported agent '{agent}'. Expected 'acp', 'pi' or 'icode'.",
        transient=False,
    )
