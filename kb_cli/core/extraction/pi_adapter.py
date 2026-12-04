"""Pi CLI Agent adapter with snapshot isolation, JSON event stream parsing, and process-tree timeout kill."""

from __future__ import annotations

import json
import os
import re
import shlex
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


def _extract_text_from_content(content: Any) -> str:
    """Extract concatenated text from string or Pi/ACP content block list."""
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


def _extract_candidate_from_event(ev: dict[str, Any]) -> dict[str, Any] | None:
    if "items" in ev and "schema_version" in ev:
        return ev
    if isinstance(ev.get("candidate"), dict) and "items" in ev["candidate"]:
        return ev["candidate"]
    etype = ev.get("type")
    if etype in ("message_end", "turn_end", "agent_end", "result"):
        for key in ("content", "text", "output"):
            text_val = _extract_text_from_content(ev.get(key))
            if text_val:
                parsed = _extract_json_from_text(text_val)
                if parsed is not None:
                    return parsed
        msg = ev.get("message")
        if isinstance(msg, dict):
            text_val = _extract_text_from_content(msg.get("content"))
            if text_val:
                parsed = _extract_json_from_text(text_val)
                if parsed is not None:
                    return parsed
        messages = ev.get("messages")
        if isinstance(messages, list):
            for m in reversed(messages):
                if isinstance(m, dict) and m.get("role") == "assistant":
                    text_val = _extract_text_from_content(m.get("content"))
                    if text_val:
                        parsed = _extract_json_from_text(text_val)
                        if parsed is not None:
                            return parsed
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
        "Write the final JSON to `candidate.json` in the snapshot directory (or output valid JSON directly) "
        "with keys 'schema_version' and 'items' (each item having kind, title, content, evidences)."
    ).strip()


_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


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
        return [text], direct_which, {}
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
        return [exe, *cmd_tokens[1:]], exe_which, env_overrides
    return None


def build_pi_command(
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


def _build_acp_skill_section(skill_files: list[Path]) -> str:
    """Inline SKILL.md contents for ACP agents so skills apply even if project trust blocks cwd discovery."""
    blocks: list[str] = []
    for sf in skill_files:
        if sf.is_file():
            try:
                content = sf.read_text(encoding="utf-8").strip()
            except Exception:
                content = ""
            if content:
                blocks.append(f'<skill path="{sf}">\n{content}\n</skill>')
                continue
        blocks.append(f"Use skill file: {sf}")
    return "\n\n".join(blocks)


def _iter_acp_config_choices(opt: dict[str, Any]) -> list[dict[str, Any]]:
    choices: list[dict[str, Any]] = []
    for entry in opt.get("options") or []:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("options"), list):
            for sub in entry["options"]:
                if isinstance(sub, dict):
                    choices.append(sub)
        else:
            choices.append(entry)
    return choices


def _parse_acp_model_value(val: str) -> tuple[str, str]:
    if val.startswith("[") and val.endswith("]"):
        try:
            arr = json.loads(val)
            if isinstance(arr, list) and len(arr) >= 2:
                return str(arr[0] or "").strip(), str(arr[1] or "").strip()
        except Exception:
            pass
    if "/" in val:
        prov, mod = val.split("/", 1)
        return prov, mod
    return "", val


def _match_acp_model_option(config_options: Any, model: str, provider: str = "") -> str | None:
    if not isinstance(config_options, list) or not model:
        return None
    for opt in config_options:
        if not isinstance(opt, dict) or (opt.get("id") != "model" and opt.get("category") != "model"):
            continue
        target_with_prov = f"{provider}/{model}" if provider and "/" not in model else model
        for ch in _iter_acp_config_choices(opt):
            val = str(ch.get("value") or "")
            if not val:
                continue
            ch_prov, ch_mod = _parse_acp_model_value(val)
            ch_full = f"{ch_prov}/{ch_mod}" if ch_prov else ch_mod
            if provider:
                if ch_prov == provider and (ch_mod == model or ch_full == target_with_prov or val == model):
                    return val
            elif val == target_with_prov or val == model or ch_mod == model or ch_full == model:
                return val
    return None


def _find_acp_thought_option_id(config_options: Any) -> str | None:
    if not isinstance(config_options, list):
        return None
    for opt in config_options:
        if not isinstance(opt, dict):
            continue
        if opt.get("category") == "thought_level" or opt.get("id") in ("thought_level", "reasoning_effort"):
            return str(opt.get("id") or "")
    return None


def _match_acp_available_model(models_obj: Any, model: str, provider: str = "") -> str | None:
    if not isinstance(models_obj, dict) or not model:
        return None
    target_with_prov = f"{provider}/{model}" if provider and "/" not in model else model
    for am in models_obj.get("availableModels") or []:
        if not isinstance(am, dict):
            continue
        mid = str(am.get("modelId") or am.get("id") or "")
        if not mid:
            continue
        if mid == target_with_prov or mid == model or mid.endswith(f"/{model}"):
            return mid
    return None


def run_acp_agent(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    timeout_sec: int = 1800,
    acp_bin: str | None = None,
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> PiRunResult:
    """Invoke an ACP-compatible agent over stdio JSON-RPC 2.0 (initialize -> session/new -> session/prompt)."""
    raw_bin = acp_bin or os.environ.get("KB_ACP_BIN") or "pi-acp"
    resolved = resolve_agent_command(raw_bin)
    if resolved is None:
        raise PiExecutionError(
            "ACP_BINARY_NOT_FOUND",
            f"ACP binary '{raw_bin}' not found in PATH.",
            transient=False,
        )
    acp_cmd, _, acp_env_overrides = resolved

    env = os.environ.copy()
    env.update(acp_env_overrides)
    env["KB_EXTRACT_SNAPSHOT_DIR"] = str(snapshot_dir)
    env.pop("PI_NO_PROJECT_CONFIG", None)

    proc = subprocess.Popen(
        acp_cmd,
        cwd=str(snapshot_dir),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )

    events: list[dict[str, Any]] = []
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    chunks: list[str] = []
    responses: dict[int, dict[str, Any]] = {}
    resp_cond = threading.Condition()
    stop_hb = threading.Event()

    def _read_stdout() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            stdout_lines.append(line)
            s = line.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                with resp_cond:
                    responses[int(msg["id"])] = msg
                    resp_cond.notify_all()
            elif msg.get("method") == "session/update":
                params = msg.get("params") or {}
                upd = params.get("update") or {}
                s_upd = upd.get("sessionUpdate")
                if s_upd == "agent_message_chunk":
                    content = upd.get("content") or {}
                    text_part = content.get("text") if isinstance(content, dict) else ""
                    if text_part:
                        chunks.append(text_part)
                        norm_ev = {
                            "type": "message_update",
                            "assistantMessageEvent": {"type": "text_delta", "delta": text_part},
                        }
                        events.append(norm_ev)
                        if on_event is not None:
                            on_event(norm_ev)
                elif s_upd in ("tool_call", "tool_call_update"):
                    norm_ev = {"type": s_upd, "title": upd.get("title") or upd.get("toolCallId") or s_upd}
                    events.append(norm_ev)
                    if on_event is not None:
                        on_event(norm_ev)

    def _read_stderr() -> None:
        if proc.stderr is None:
            return
        for line in proc.stderr:
            stderr_lines.append(line)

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
    t_hb = threading.Thread(target=_heartbeat_loop, daemon=True) if on_heartbeat is not None else None
    if t_hb is not None:
        t_hb.start()

    def _rpc_call(req_id: int, method: str, params: dict[str, Any], wait_sec: float) -> dict[str, Any]:
        assert proc.stdin is not None
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        with resp_cond:
            if not resp_cond.wait_for(lambda: req_id in responses or proc.poll() is not None, timeout=wait_sec):
                raise subprocess.TimeoutExpired(cmd=acp_cmd, timeout=wait_sec)
            if req_id not in responses:
                raise PiExecutionError("AGENT_FAILED", f"ACP process exited before responding to '{method}'.", transient=True)
            resp = responses[req_id]
        if "error" in resp:
            err = resp["error"]
            raise PiExecutionError("AGENT_FAILED", str((err or {}).get("message") or err)[:500], transient=False)
        return resp.get("result") or {}

    try:
        _rpc_call(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}}, min(30.0, float(timeout_sec)))
        sess_res = _rpc_call(2, "session/new", {"cwd": str(snapshot_dir), "mcpServers": []}, min(30.0, float(timeout_sec)))
        session_id = str(sess_res.get("sessionId") or "")
        next_id = 3
        matched_model = _match_acp_model_option(sess_res.get("configOptions"), model, provider)
        if matched_model and matched_model != next((o.get("currentValue") for o in (sess_res.get("configOptions") or []) if isinstance(o, dict) and o.get("id") == "model"), None):
            try:
                _rpc_call(
                    next_id,
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "model", "value": matched_model},
                    min(15.0, float(timeout_sec)),
                )
            except PiExecutionError:
                pass
            next_id += 1
        elif (avail_mid := _match_acp_available_model(sess_res.get("models"), model, provider)):
            try:
                _rpc_call(
                    next_id,
                    "session/set_model",
                    {"sessionId": session_id, "modelId": avail_mid},
                    min(15.0, float(timeout_sec)),
                )
            except PiExecutionError:
                pass
            next_id += 1
        if thinking.strip():
            thought_opt_id = _find_acp_thought_option_id(sess_res.get("configOptions")) or "thought_level"
            try:
                _rpc_call(
                    next_id,
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": thought_opt_id, "value": thinking.strip()},
                    min(15.0, float(timeout_sec)),
                )
            except PiExecutionError:
                pass
            next_id += 1
        skill_section = _build_acp_skill_section(skill_files)
        skill_block = f"\n\n{skill_section}" if skill_section else ""
        sys_prefix = f"[System Prompt]\n{system_prompt.strip()}\n\n" if system_prompt.strip() else ""
        full_prompt = sys_prefix + build_pi_prompt(snapshot_dir, prompt) + f"\nModel hint: {model}{skill_block}"
        prompt_res = _rpc_call(
            next_id,
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": full_prompt}]},
            float(timeout_sec),
        )
        if on_event is not None:
            on_event({"type": "message_end", "message": {"role": "assistant", "content": "".join(chunks)}})
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5.0)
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
        raise PiExecutionError("AGENT_TIMEOUT", f"ACP agent timed out after {timeout_sec}s; process tree terminated.", transient=True)
    finally:
        stop_hb.set()

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    if t_hb is not None:
        t_hb.join(timeout=1.0)

    full_text = "".join(chunks)
    candidate = _extract_json_from_text(full_text) if full_text else None
    if candidate is None and isinstance(prompt_res, dict):
        candidate = _extract_candidate_from_event({"type": "result", **prompt_res})
    if candidate is None:
        for fname in ("candidate.json", "out.json", "output.json"):
            cand_file = snapshot_dir / fname
            if cand_file.is_file():
                try:
                    loaded = json.loads(cand_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and "items" in loaded:
                        candidate = loaded
                        break
                except Exception:
                    pass
    if candidate is None:
        raise PiExecutionError("INVALID_AGENT_OUTPUT", "ACP agent finished without producing valid candidate JSON.", transient=False)
    return PiRunResult(candidate=candidate, events=events, raw_stdout="".join(stdout_lines))


def run_pi_agent(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    timeout_sec: int = 1800,
    pi_bin: str | None = None,
    agent: str = "pi",
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    tools: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> PiRunResult:
    """Invoke Pi CLI (or ACP agent when agent='acp') in isolated snapshot cwd."""
    if agent.lower() == "acp":
        return run_acp_agent(
            snapshot_dir=snapshot_dir,
            model=model,
            prompt=prompt,
            skill_files=skill_files,
            timeout_sec=timeout_sec,
            acp_bin=pi_bin,
            provider=provider,
            thinking=thinking,
            system_prompt=system_prompt,
            on_event=on_event,
            on_heartbeat=on_heartbeat,
            heartbeat_interval_sec=heartbeat_interval_sec,
        )
    raw_bin = pi_bin or os.environ.get("KB_PI_BIN") or "pi"
    resolved = resolve_agent_command(raw_bin)
    if resolved is None:
        raise PiExecutionError(
            "PI_BINARY_NOT_FOUND",
            f"Pi CLI binary '{raw_bin}' not found in PATH.",
            transient=False,
        )
    pi_cmd, _, pi_env_overrides = resolved

    full_prompt = build_pi_prompt(snapshot_dir, prompt)
    cmd = build_pi_command(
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
                found = _extract_candidate_from_event(ev)
                if found is not None:
                    candidate = found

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

    if candidate is None:
        for fname in ("candidate.json", "out.json", "output.json"):
            cand_file = snapshot_dir / fname
            if cand_file.is_file():
                try:
                    loaded = json.loads(cand_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and "items" in loaded:
                        candidate = loaded
                        break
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
