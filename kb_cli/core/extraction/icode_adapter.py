"""iCode CLI (headless ``icode run``) extraction adapter.

iCode exposes three invocation forms: the TUI, an ACP stdio server (``icode acp``)
and a headless CLI (``icode run``). ACP agents are already covered by
``acp_client``; this module adds the CLI form so a profile can use
``agent: icode``.

The CLI form has no skill flag, so the run uses the job snapshot directory as
the iCode workdir (``-C``) where ``.agents/skills/`` already lives; iCode
discovers those skills natively. The rendered prompt is written to a file in
that workdir and passed with ``-t`` to stay clear of argv size limits.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

from kb_cli.core.extraction.agent_adapter import (
    AgentExecutionError,
    AgentRunResult,
    build_extraction_prompt,
    extract_json_from_text,
    load_candidate_from_snapshot,
    resolve_agent_command,
    run_subprocess_with_heartbeat,
    run_with_repair_loop,
)

DEFAULT_ICODE_BIN = "icode"
DEFAULT_ICODE_AGENT = "Code"
ENV_ICODE_BIN = "KB_ICODE_BIN"
PROMPT_FILE_NAME = "agent-prompt.txt"

# iCode emits ``{"error": ..., "code": ...}`` on stderr for expected failures.
# Unknown codes still surface as AGENT_FAILED so callers keep one fallback branch.
ICODE_ERROR_CODE_MAP: dict[str, tuple[str, bool]] = {
    "model_profile_not_found": ("ICODE_MODEL_NOT_FOUND", False),
    "agent_profile_not_found": ("ICODE_AGENT_NOT_FOUND", False),
    "workspace_not_found": ("ICODE_WORKSPACE_NOT_FOUND", False),
    "session_not_found": ("ICODE_SESSION_NOT_FOUND", False),
}


def build_icode_cli_command(
    *,
    resolved_bin: str | list[str],
    agent_profile: str = DEFAULT_ICODE_AGENT,
    model: str = "",
    workdir: Path | str | None = None,
    prompt_file: str | None = None,
    prompt: str | None = None,
    quiet: bool = True,
) -> list[str]:
    """Build the ``icode run`` argv used for an extraction job."""
    prefix = [resolved_bin] if isinstance(resolved_bin, str) else list(resolved_bin)
    cmd: list[str] = [*prefix, "run"]
    profile = (agent_profile or DEFAULT_ICODE_AGENT).strip()
    if profile:
        cmd.extend(["-a", profile])
    if model.strip():
        cmd.extend(["-m", model.strip()])
    if workdir is not None:
        cmd.extend(["-C", str(workdir)])
    if prompt_file:
        cmd.extend(["-t", prompt_file])
    if quiet:
        cmd.append("-q")
    cmd.append("--json")
    if prompt:
        cmd.append(prompt)
    return cmd


def _skill_hint(skill_files: list[Path], workdir: Path) -> str:
    """Point the agent at skills already unpacked into the workdir."""
    hints: list[str] = []
    for sf in skill_files:
        try:
            rel = sf.relative_to(workdir).as_posix()
        except ValueError:
            rel = str(sf)
        hints.append(rel)
    if not hints:
        return ""
    return "\nSkills available in this workspace (read the ones relevant to the task): " + ", ".join(hints)


def compose_icode_prompt(
    *,
    snapshot_dir: Path,
    prompt: str,
    workdir: Path,
    skill_files: list[Path],
    system_prompt: str = "",
) -> str:
    """Compose the prompt text written to the snapshot for ``-t``."""
    sys_prefix = f"[System Prompt]\n{system_prompt.strip()}\n\n" if system_prompt.strip() else ""
    return sys_prefix + build_extraction_prompt(snapshot_dir, prompt) + _skill_hint(skill_files, workdir)


def _parse_stdout_result(stdout: str) -> tuple[str, dict[str, Any] | None]:
    """Return (final text, last JSON object) from iCode's ``--json`` stdout."""
    last_obj: dict[str, Any] | None = None
    texts: list[str] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            texts.append(line)
            continue
        if isinstance(obj, dict):
            last_obj = obj
            res = obj.get("result")
            if isinstance(res, str) and res.strip():
                texts.append(res)
    return "\n".join(texts).strip(), last_obj


def _parse_icode_error(stderr: str) -> tuple[str, str] | None:
    """Extract (code, message) from iCode's JSON error payload on stderr."""
    for raw in stderr.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and (obj.get("code") or obj.get("error")):
            return str(obj.get("code") or ""), str(obj.get("error") or obj.get("message") or "")
    return None


def _run_icode_once(
    *,
    snapshot_dir: Path,
    workdir: Path,
    model: str,
    agent_profile: str,
    full_prompt: str,
    prompt_file: str,
    timeout_sec: int = 1800,
    agent_bin: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> AgentRunResult:
    """Run ``icode run`` once and return the parsed candidate."""
    raw_bin = agent_bin or os.environ.get(ENV_ICODE_BIN) or DEFAULT_ICODE_BIN
    resolved = resolve_agent_command(raw_bin)
    if resolved is None:
        raise AgentExecutionError(
            "ICODE_BINARY_NOT_FOUND",
            f"iCode binary '{raw_bin}' not found in PATH; set agent_bin or {ENV_ICODE_BIN}.",
            transient=False,
        )
    base_cmd, binary_path, env_overrides = resolved

    prompt_path = workdir / prompt_file
    prompt_path.write_text(full_prompt, encoding="utf-8")

    cmd = build_icode_cli_command(
        resolved_bin=base_cmd,
        agent_profile=agent_profile,
        model=model,
        workdir=workdir,
        prompt_file=prompt_file,
    )

    env = os.environ.copy()
    env.update(env_overrides)
    env["KB_EXTRACT_SNAPSHOT_DIR"] = str(snapshot_dir)

    sub_res = run_subprocess_with_heartbeat(
        cmd,
        cwd=workdir,
        env=env,
        timeout_sec=timeout_sec,
        on_heartbeat=on_heartbeat,
        heartbeat_interval_sec=heartbeat_interval_sec,
        timeout_message=f"iCode CLI timed out after {timeout_sec}s; process tree terminated.",
    )
    stdout_data = sub_res.stdout
    stderr_data = sub_res.stderr
    result_text, last_obj = _parse_stdout_result(stdout_data)

    if sub_res.returncode != 0:
        parsed_err = _parse_icode_error(stderr_data) or _parse_icode_error(stdout_data)
        if parsed_err is not None:
            err_code, err_msg = parsed_err
            mapped = ICODE_ERROR_CODE_MAP.get(err_code)
            message = f"iCode CLI failed [{err_code or 'error'}]: {err_msg[:400]}"
            if mapped is not None:
                raise AgentExecutionError(mapped[0], message, transient=mapped[1])
            transient = "rate limit" in err_msg.lower() or "timeout" in err_msg.lower()
            raise AgentExecutionError("AGENT_FAILED", message, transient=transient)
        detail = (stderr_data or stdout_data or f"iCode exited with code {sub_res.returncode}").strip()
        transient = sub_res.returncode in (75, 111) or "rate limit" in detail.lower() or "temporar" in detail.lower()
        raise AgentExecutionError("AGENT_FAILED", detail[:500], transient=transient)

    if result_text:
        if on_event is not None:
            on_event({"type": "message_end", "message": {"role": "assistant", "content": result_text}})
            on_event(
                {
                    "type": "agent_end",
                    "messages": [{"role": "assistant", "content": result_text}],
                    "duration": (last_obj or {}).get("duration"),
                    "session_id": (last_obj or {}).get("session_id"),
                }
            )

    candidate = extract_json_from_text(result_text) if result_text else None
    if candidate is None:
        candidate = load_candidate_from_snapshot(snapshot_dir)
    if candidate is None:
        tail = result_text[-400:] if result_text else (stderr_data or "")[-400:]
        raise AgentExecutionError(
            "INVALID_AGENT_OUTPUT",
            f"iCode CLI finished without producing valid candidate JSON. Output tail: {tail}",
            transient=False,
        )

    events: list[dict[str, Any]] = []
    if last_obj is not None:
        events.append(last_obj)
    return AgentRunResult(candidate=candidate, events=events, raw_stdout=stdout_data)


def run_icode_cli_agent(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    cwd: Path | None = None,
    timeout_sec: int = 1800,
    agent_bin: str | None = None,
    agent_profile: str = DEFAULT_ICODE_AGENT,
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
    """Invoke the iCode CLI with optional validation repair turns.

    ``provider``, ``thinking``, ``tools`` and ``cwd`` are accepted for signature
    parity with the other adapters but have no ``icode run`` equivalent: the
    workdir is always the job snapshot directory so ``.agents/skills`` and
    ``inputs/`` resolve without extra flags.
    """
    snapshot_dir = snapshot_dir.resolve()
    workdir = snapshot_dir

    def _run_once(full_prompt: str, prompt_file: str) -> AgentRunResult:
        return _run_icode_once(
            snapshot_dir=snapshot_dir,
            workdir=workdir,
            model=model,
            agent_profile=agent_profile,
            full_prompt=full_prompt,
            prompt_file=prompt_file,
            timeout_sec=timeout_sec,
            agent_bin=agent_bin,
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
        return _run_once(
            compose_icode_prompt(
                snapshot_dir=snapshot_dir,
                prompt=repair_prompt,
                workdir=workdir,
                skill_files=skill_files,
                system_prompt=system_prompt,
            ),
            f"agent-prompt-repair-{attempt}.txt",
        )

    return run_with_repair_loop(
        lambda: _run_once(
            compose_icode_prompt(
                snapshot_dir=snapshot_dir,
                prompt=prompt,
                workdir=workdir,
                skill_files=skill_files,
                system_prompt=system_prompt,
            ),
            PROMPT_FILE_NAME,
        ),
        validate_fn=validate_fn,
        max_repair_turns=max_repair_turns,
        repair_run=_repair,
        on_event=on_event,
    )
