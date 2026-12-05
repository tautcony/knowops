"""ACP (Agent Client Protocol) JSON-RPC 2.0 client and dialect normalization."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from kb_cli.core.extraction.agent_adapter import (
    AgentExecutionError,
    AgentRunResult,
    build_extraction_prompt,
    extract_candidate_from_event,
    extract_json_from_text,
    load_candidate_from_snapshot,
    resolve_agent_command,
)


@dataclass
class AcpModelOption:
    provider: str
    model: str
    raw_value: str
    name: str
    setter_kind: str  # "config_option" | "session_model"
    config_id: str = "model"

    def to_dict(self) -> dict[str, str]:
        return {
            "provider": self.provider,
            "model": self.model,
            "value": self.raw_value,
            "name": self.name,
        }


@dataclass
class AcpSessionCapabilities:
    session_id: str
    agent_info: dict[str, Any] = field(default_factory=dict)
    models: list[AcpModelOption] = field(default_factory=list)
    model_config_id: str = "model"
    current_model_value: str = ""
    thought_config_id: str = ""
    thought_values: list[str] = field(default_factory=list)


def parse_acp_model_value(val: str) -> tuple[str, str]:
    """Parse ACP model identifier ('["prov","mod"]', 'prov/mod', or 'mod') into (provider, model)."""
    text = val.strip()
    if text.startswith("[") and text.endswith("]"):
        try:
            arr = json.loads(text)
            if isinstance(arr, list) and len(arr) >= 2:
                return str(arr[0] or "").strip(), str(arr[1] or "").strip()
        except Exception:
            pass
    if "/" in text:
        prov, mod = text.split("/", 1)
        return prov, mod
    return "", text


def _iter_acp_config_choices(opt: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Flatten both flat options[] (pi-acp) and grouped options[].options[] (dsh)."""
    out: list[tuple[str, dict[str, Any]]] = []
    for entry in opt.get("options") or []:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("options"), list):
            group_name = str(entry.get("group") or "").strip()
            for sub in entry["options"]:
                if isinstance(sub, dict):
                    out.append((group_name, sub))
        else:
            out.append(("", entry))
    return out


def parse_acp_session_capabilities(
    sess_res: dict[str, Any],
    agent_info: dict[str, Any] | None = None,
) -> AcpSessionCapabilities:
    """Normalize model & thinking capabilities across ACP dialects (pi-acp, codex-acp, dsh)."""
    session_id = str(sess_res.get("sessionId") or "")
    models: list[AcpModelOption] = []
    seen_values: set[str] = set()
    model_config_id = "model"
    current_model_value = ""
    thought_config_id = ""
    thought_values: list[str] = []

    def _add_model(val: str, name: str, *, setter_kind: str, config_id: str) -> None:
        raw = val.strip()
        if not raw or raw in seen_values:
            return
        seen_values.add(raw)
        prov, mod = parse_acp_model_value(raw)
        models.append(
            AcpModelOption(
                provider=prov,
                model=mod,
                raw_value=raw,
                name=name.strip() or mod,
                setter_kind=setter_kind,
                config_id=config_id,
            )
        )

    for opt in sess_res.get("configOptions") or []:
        if not isinstance(opt, dict):
            continue
        opt_id = str(opt.get("id") or "")
        opt_cat = str(opt.get("category") or "")
        if opt_id == "model" or opt_cat == "model":
            model_config_id = opt_id or "model"
            current_model_value = str(opt.get("currentValue") or "")
            for group_name, ch in _iter_acp_config_choices(opt):
                ch_val = str(ch.get("value") or "")
                ch_name = str(ch.get("name") or "")
                display_name = f"{group_name}: {ch_name}" if group_name and ch_name else ch_name
                _add_model(ch_val, display_name, setter_kind="config_option", config_id=model_config_id)
        elif opt_cat == "thought_level" or opt_id in ("thought_level", "reasoning_effort"):
            thought_config_id = opt_id
            for _, ch in _iter_acp_config_choices(opt):
                tval = str(ch.get("value") or "").strip()
                if tval:
                    thought_values.append(tval)

    raw_models = sess_res.get("models")
    if isinstance(raw_models, dict):
        if not current_model_value and raw_models.get("currentModelId"):
            current_model_value = str(raw_models.get("currentModelId") or "")
        for am in raw_models.get("availableModels") or []:
            if not isinstance(am, dict):
                continue
            mid = str(am.get("modelId") or am.get("id") or "")
            _add_model(mid, str(am.get("name") or mid), setter_kind="session_model", config_id="model")

    return AcpSessionCapabilities(
        session_id=session_id,
        agent_info=agent_info or {},
        models=models,
        model_config_id=model_config_id,
        current_model_value=current_model_value,
        thought_config_id=thought_config_id,
        thought_values=thought_values,
    )


def match_acp_model(
    caps: AcpSessionCapabilities,
    model: str,
    provider: str = "",
) -> AcpModelOption | None:
    if not model:
        return None
    target_with_prov = f"{provider}/{model}" if provider and "/" not in model else model
    for item in caps.models:
        full_name = f"{item.provider}/{item.model}" if item.provider else item.model
        if provider:
            if item.provider == provider and (
                item.model == model or full_name == target_with_prov or item.raw_value == model
            ):
                return item
        elif (
            item.raw_value == target_with_prov
            or item.raw_value == model
            or item.model == model
            or full_name == model
        ):
            return item
    return None


def build_acp_skill_section(skill_files: list[Path]) -> str:
    """Inline SKILL.md contents for ACP agents so skills apply regardless of cwd trust gating."""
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


class _AcpJsonRpcTransport:
    """Stdio JSON-RPC 2.0 transport with process-tree timeout kill and session/update translation."""

    def __init__(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_heartbeat: Callable[[], None] | None = None,
        heartbeat_interval_sec: float = 15.0,
    ) -> None:
        self.cmd = cmd
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.events: list[dict[str, Any]] = []
        self.stdout_lines: list[str] = []
        self.stderr_lines: list[str] = []
        self.chunks: list[str] = []
        self._tool_calls: dict[str, dict[str, Any]] = {}
        self._responses: dict[int, dict[str, Any]] = {}
        self._cond = threading.Condition()
        self._stop_hb = threading.Event()
        self._next_id = 1
        self._on_event = on_event
        self._on_heartbeat = on_heartbeat
        self._hb_interval = heartbeat_interval_sec

        self._t_out = threading.Thread(target=self._read_stdout, daemon=True)
        self._t_err = threading.Thread(target=self._read_stderr, daemon=True)
        self._t_out.start()
        self._t_err.start()
        self._t_hb = threading.Thread(target=self._heartbeat_loop, daemon=True) if on_heartbeat is not None else None
        if self._t_hb is not None:
            self._t_hb.start()

    def _read_stdout(self) -> None:
        try:
            if self.proc.stdout is None:
                return
            for line in self.proc.stdout:
                self.stdout_lines.append(line)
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
                    with self._cond:
                        self._responses[int(msg["id"])] = msg
                        self._cond.notify_all()
                elif msg.get("method") == "session/update":
                    params = msg.get("params") or {}
                    upd = params.get("update") or {}
                    s_upd = upd.get("sessionUpdate")
                    if s_upd == "agent_message_chunk":
                        content = upd.get("content") or {}
                        text_part = content.get("text") if isinstance(content, dict) else ""
                        if text_part:
                            self.chunks.append(text_part)
                            norm_ev = {
                                "type": "message_update",
                                "assistantMessageEvent": {"type": "text_delta", "delta": text_part},
                            }
                            self.events.append(norm_ev)
                            if self._on_event is not None:
                                self._on_event(norm_ev)
                    elif s_upd in ("tool_call", "tool_call_update"):
                        norm_ev = self._normalize_acp_tool_event(s_upd, upd)
                        self.events.append(norm_ev)
                        if self._on_event is not None:
                            self._on_event(norm_ev)
                    elif s_upd == "usage_update":
                        u_meta = upd.get("_meta") if isinstance(upd.get("_meta"), dict) else {}
                        raw_u = upd.get("usage") or u_meta.get("usage")
                        if not isinstance(raw_u, dict) and (upd.get("used") is not None or upd.get("cost") is not None):
                            raw_u = {
                                "totalTokens": upd.get("used") or 0,
                                "cost": upd.get("cost"),
                            }
                        if isinstance(raw_u, dict):
                            norm_ev = {
                                "type": "usage_update",
                                "usage": raw_u,
                                "model": upd.get("model") or u_meta.get("model"),
                            }
                            self.events.append(norm_ev)
                            if self._on_event is not None:
                                self._on_event(norm_ev)
        finally:
            with self._cond:
                self._cond.notify_all()

    @staticmethod
    def _normalize_acp_args(raw_input: Any, raw_title: str, tc_id: str, kind: str) -> dict[str, Any] | None:
        args: dict[str, Any] | None = None
        if isinstance(raw_input, dict):
            args = dict(raw_input)
            cmd_val = args.get("command") or args.get("cmd")
            if isinstance(cmd_val, list):
                if len(cmd_val) == 3 and cmd_val[1] in ("-lc", "-c"):
                    args["command"] = str(cmd_val[2])
                else:
                    args["command"] = " ".join(str(x) for x in cmd_val)
            elif cmd_val is not None and "command" not in args:
                args["command"] = str(cmd_val)
        elif isinstance(raw_input, str) and raw_input.strip():
            args = {"command": raw_input.strip()}
        if (not args or not (args.get("command") or args.get("path") or args.get("query"))) and raw_title and raw_title != tc_id and not raw_title.startswith("exec-"):
            args = dict(args or {})
            if kind in ("execute", "bash", "shell", ""):
                args.setdefault("command", raw_title)
            else:
                args.setdefault("summary", raw_title)
        return args

    @staticmethod
    def _normalize_acp_output(upd: dict[str, Any]) -> str:
        parts: list[str] = []
        raw_out = upd.get("rawOutput")
        if isinstance(raw_out, str) and raw_out:
            parts.append(raw_out)
        elif isinstance(raw_out, dict):
            for k in ("output", "stdout", "text", "stderr"):
                val = raw_out.get(k)
                if isinstance(val, str) and val:
                    parts.append(val)

        meta = upd.get("_meta")
        if isinstance(meta, dict):
            # pi-acp sends _meta.terminal_output.data; codex-acp sends _meta.terminal_output_delta.data
            for key in ("terminal_output", "terminal_output_delta"):
                term = meta.get(key)
                if isinstance(term, dict) and isinstance(term.get("data"), str) and term["data"]:
                    parts.append(term["data"])

        content = upd.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    inner = block.get("content") if block.get("type") == "content" else block
                    if isinstance(inner, dict) and isinstance(inner.get("text"), str) and inner["text"]:
                        parts.append(inner["text"])
                    elif isinstance(block.get("text"), str) and block["text"]:
                        parts.append(block["text"])
        return "".join(parts)

    def _normalize_acp_tool_event(self, s_upd: str, upd: dict[str, Any]) -> dict[str, Any]:
        tc_id = str(upd.get("toolCallId") or upd.get("tool_call_id") or "")
        state = self._tool_calls.setdefault(
            tc_id,
            {"toolName": "", "kind": "", "name": "", "title": "", "args": None, "output_chunks": []},
        )
        if upd.get("kind"):
            state["kind"] = str(upd["kind"])
        if upd.get("name"):
            state["name"] = str(upd["name"])
        if upd.get("title"):
            state["title"] = str(upd["title"])

        kind = state["kind"]
        name = state["name"]
        title = state["title"]
        if kind == "execute":
            tool_name = "bash"
        elif kind and kind != "other":
            tool_name = kind
        elif name:
            tool_name = name
        elif title and title != tc_id and not title.startswith("exec-"):
            tool_name = title
        else:
            tool_name = "tool"
        state["toolName"] = tool_name

        parsed_args = self._normalize_acp_args(
            upd.get("rawInput"),
            title if state["args"] is None else "",
            tc_id,
            kind,
        )
        if parsed_args is not None:
            state["args"] = parsed_args

        out_chunk = self._normalize_acp_output(upd)
        if out_chunk:
            state["output_chunks"].append(out_chunk)
        full_output = "".join(state["output_chunks"]).strip()

        raw_status = str(upd.get("status") or "").strip().lower()
        if raw_status in ("completed", "done", "success", "succeeded"):
            ev: dict[str, Any] = {
                "type": "tool_execution_end",
                "toolCallId": tc_id,
                "toolName": tool_name,
                "isError": False,
            }
            if state["args"] is not None:
                ev["args"] = state["args"]
            if full_output:
                ev["result"] = full_output
            return ev
        if raw_status in ("failed", "error", "cancelled", "rejected"):
            ev = {
                "type": "tool_execution_end",
                "toolCallId": tc_id,
                "toolName": tool_name,
                "isError": True,
            }
            if state["args"] is not None:
                ev["args"] = state["args"]
            if full_output:
                ev["result"] = full_output
            return ev

        ev_type = "tool_execution_start" if s_upd == "tool_call" else "tool_execution_update"
        ev = {
            "type": ev_type,
            "toolCallId": tc_id,
            "toolName": tool_name,
        }
        if state["args"] is not None:
            ev["args"] = state["args"]
        if full_output:
            ev["partialResult"] = full_output
        return ev

    def _read_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        for line in self.proc.stderr:
            self.stderr_lines.append(line)

    def _heartbeat_loop(self) -> None:
        interval = max(0.1, float(self._hb_interval))
        while not self._stop_hb.wait(interval):
            if self._on_heartbeat is not None:
                try:
                    self._on_heartbeat()
                except Exception:
                    pass

    def call(self, method: str, params: dict[str, Any], wait_sec: float) -> dict[str, Any]:
        assert self.proc.stdin is not None
        req_id = self._next_id
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        with self._cond:
            if not self._cond.wait_for(lambda: req_id in self._responses or self.proc.poll() is not None, timeout=wait_sec):
                raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=wait_sec)
            if req_id not in self._responses:
                raise AgentExecutionError("AGENT_FAILED", f"ACP process exited before responding to '{method}'.", transient=True)
            resp = self._responses[req_id]
        if "error" in resp:
            err = resp["error"]
            raise AgentExecutionError("AGENT_FAILED", str((err or {}).get("message") or err)[:500], transient=False)
        return resp.get("result") or {}

    def kill_tree(self) -> None:
        self._stop_hb.set()
        try:
            if self.proc.poll() is None:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=2.0)
        except Exception:
            pass
        self._t_out.join(timeout=1.5)
        self._t_err.join(timeout=1.5)
        if self._t_hb is not None:
            self._t_hb.join(timeout=1.0)

    def close(self) -> None:
        self._stop_hb.set()
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            self.kill_tree()
        self._t_out.join(timeout=5.0)
        self._t_err.join(timeout=5.0)
        if self._t_hb is not None:
            self._t_hb.join(timeout=1.0)


def probe_acp_capabilities(
    resolved_cmd: list[str],
    cwd: Path,
    env_overrides: dict[str, str],
    timeout_sec: float = 20.0,
) -> tuple[AcpSessionCapabilities | None, str]:
    """Perform lightweight ACP initialize -> session/new to inspect available models & options."""
    resolved_cwd = cwd.resolve()
    run_env = os.environ.copy()
    run_env.update(env_overrides)
    run_env.pop("PI_NO_PROJECT_CONFIG", None)
    try:
        transport = _AcpJsonRpcTransport(resolved_cmd, cwd=resolved_cwd, env=run_env)
    except Exception as exc:
        return None, str(exc)[:200]

    try:
        init_res = transport.call(
            "initialize",
            {"protocolVersion": 1, "clientCapabilities": {}},
            timeout_sec,
        )
        sess_res = transport.call(
            "session/new",
            {"cwd": str(resolved_cwd), "mcpServers": []},
            timeout_sec,
        )
        caps = parse_acp_session_capabilities(sess_res, agent_info=init_res.get("agentInfo") or {})
        return caps, ""
    except subprocess.TimeoutExpired:
        return None, f"ACP probe timed out after {int(timeout_sec)}s"
    except AgentExecutionError as exc:
        return None, exc.message[:200]
    except Exception as exc:
        return None, str(exc)[:200]
    finally:
        transport.kill_tree()


def _build_repair_prompt(error_msg: str, attempt: int, max_repairs: int) -> str:
    return (
        f"Validation failed (repair attempt {attempt}/{max_repairs}):\n"
        f"{error_msg}\n\n"
        "Please inspect the exact line numbers in the snapshot inputs, "
        "fix the failing items/evidences so every `quote` matches `start_line..end_line` verbatim, "
        "and output the complete corrected JSON."
    )


def _snapshot_candidate_mtime(snapshot_dir: Path) -> int | None:
    for fname in ("candidate.json", "out.json", "output.json"):
        p = snapshot_dir / fname
        if p.is_file():
            try:
                return p.stat().st_mtime_ns
            except OSError:
                pass
    return None


def run_acp_session(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    cwd: Path | None = None,
    timeout_sec: int = 1800,
    acp_bin: str | None = None,
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    validate_fn: Callable[[dict[str, Any]], None] | None = None,
    max_repair_turns: int = 2,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> AgentRunResult:
    """Invoke an ACP-compatible agent over stdio JSON-RPC 2.0 (initialize -> session/new -> configure -> session/prompt)."""
    raw_bin = acp_bin or os.environ.get("KB_ACP_BIN") or "pi-acp"
    resolved = resolve_agent_command(raw_bin)
    if resolved is None:
        raise AgentExecutionError(
            "ACP_BINARY_NOT_FOUND",
            f"ACP command '{raw_bin}' not found in PATH.",
            transient=False,
        )
    acp_cmd, _, acp_env_overrides = resolved

    snapshot_dir = snapshot_dir.resolve()
    working_dir = cwd.resolve() if cwd is not None else snapshot_dir
    env = os.environ.copy()
    env.update(acp_env_overrides)
    env["KB_EXTRACT_SNAPSHOT_DIR"] = str(snapshot_dir)
    env.pop("PI_NO_PROJECT_CONFIG", None)

    transport = _AcpJsonRpcTransport(
        acp_cmd,
        cwd=working_dir,
        env=env,
        on_event=on_event,
        on_heartbeat=on_heartbeat,
        heartbeat_interval_sec=heartbeat_interval_sec,
    )

    try:
        init_res = transport.call(
            "initialize",
            {"protocolVersion": 1, "clientCapabilities": {}},
            min(30.0, float(timeout_sec)),
        )
        sess_res = transport.call(
            "session/new",
            {"cwd": str(working_dir), "mcpServers": []},
            min(30.0, float(timeout_sec)),
        )
        caps = parse_acp_session_capabilities(sess_res, agent_info=init_res.get("agentInfo") or {})

        matched = match_acp_model(caps, model, provider)
        if matched is not None:
            try:
                if matched.setter_kind == "config_option" and matched.raw_value != caps.current_model_value:
                    transport.call(
                        "session/set_config_option",
                        {"sessionId": caps.session_id, "configId": matched.config_id, "value": matched.raw_value},
                        min(15.0, float(timeout_sec)),
                    )
                elif matched.setter_kind == "session_model" and matched.raw_value != caps.current_model_value:
                    transport.call(
                        "session/set_model",
                        {"sessionId": caps.session_id, "modelId": matched.raw_value},
                        min(15.0, float(timeout_sec)),
                    )
            except AgentExecutionError:
                pass

        if thinking.strip():
            thought_opt_id = caps.thought_config_id or "thought_level"
            try:
                transport.call(
                    "session/set_config_option",
                    {"sessionId": caps.session_id, "configId": thought_opt_id, "value": thinking.strip()},
                    min(15.0, float(timeout_sec)),
                )
            except AgentExecutionError:
                pass

        skill_section = build_acp_skill_section(skill_files)
        skill_block = f"\n\n{skill_section}" if skill_section else ""
        sys_prefix = f"[System Prompt]\n{system_prompt.strip()}\n\n" if system_prompt.strip() else ""
        full_prompt = sys_prefix + build_extraction_prompt(snapshot_dir, prompt) + f"\nModel hint: {model}{skill_block}"

        def _extract_turn_candidate(prompt_res_obj: Any, prev_mtime: int | None) -> dict[str, Any] | None:
            full_text = "".join(transport.chunks)
            cand = extract_json_from_text(full_text) if full_text else None
            if cand is None and isinstance(prompt_res_obj, dict):
                cand = extract_candidate_from_event({"type": "result", **prompt_res_obj})
            if cand is None:
                cur_mtime = _snapshot_candidate_mtime(snapshot_dir)
                if cur_mtime is not None and cur_mtime != prev_mtime:
                    cand = load_candidate_from_snapshot(snapshot_dir)
                elif prev_mtime is None:
                    cand = load_candidate_from_snapshot(snapshot_dir)
            return cand

        def _emit_acp_message_end(res_obj: Any) -> None:
            if on_event is None:
                return
            msg_payload: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(transport.chunks),
            }
            ev_payload: dict[str, Any] = {"type": "message_end", "message": msg_payload}
            if isinstance(res_obj, dict):
                meta_obj = res_obj.get("_meta") if isinstance(res_obj.get("_meta"), dict) else {}
                usage_obj = res_obj.get("usage") or meta_obj.get("usage")
                if isinstance(usage_obj, dict):
                    msg_payload["usage"] = usage_obj
                model_val = res_obj.get("model") or meta_obj.get("model")
                if isinstance(model_val, str) and model_val.strip():
                    msg_payload["model"] = model_val.strip()
            on_event(ev_payload)

        prev_mtime = _snapshot_candidate_mtime(snapshot_dir)
        prompt_res = transport.call(
            "session/prompt",
            {"sessionId": caps.session_id, "prompt": [{"type": "text", "text": full_prompt}]},
            float(timeout_sec),
        )
        _emit_acp_message_end(prompt_res)

        candidate = _extract_turn_candidate(prompt_res, prev_mtime)
        repairs_left = max(0, int(max_repair_turns))
        repair_attempt = 0
        while repairs_left > 0:
            if candidate is None:
                err_msg = "Agent finished without producing valid candidate JSON with keys 'schema_version' and 'items'."
            elif validate_fn is not None:
                try:
                    validate_fn(candidate)
                    break
                except Exception as exc:
                    err_msg = str(getattr(exc, "message", None) or exc)
            else:
                break

            repair_attempt += 1
            repairs_left -= 1
            if on_event is not None:
                on_event({
                    "type": "repair_requested",
                    "attempt": repair_attempt,
                    "max_attempts": repair_attempt + repairs_left,
                    "message": f"Validation failed ({err_msg[:220]}); requesting in-session repair ({repair_attempt}/{repair_attempt + repairs_left}).",
                })
            transport.chunks.clear()
            prev_mtime = _snapshot_candidate_mtime(snapshot_dir)
            repair_prompt = _build_repair_prompt(err_msg, repair_attempt, repair_attempt + repairs_left)
            repair_prompt = build_extraction_prompt(snapshot_dir, repair_prompt)
            prompt_res = transport.call(
                "session/prompt",
                {"sessionId": caps.session_id, "prompt": [{"type": "text", "text": repair_prompt}]},
                float(timeout_sec),
            )
            _emit_acp_message_end(prompt_res)
            candidate = _extract_turn_candidate(prompt_res, prev_mtime)

        transport.close()
    except subprocess.TimeoutExpired:
        transport.kill_tree()
        raise AgentExecutionError(
            "AGENT_TIMEOUT",
            f"ACP agent timed out after {timeout_sec}s; process tree terminated.",
            transient=True,
        )

    if candidate is None:
        raise AgentExecutionError(
            "INVALID_AGENT_OUTPUT",
            "ACP agent finished without producing valid candidate JSON.",
            transient=False,
        )
    if validate_fn is not None:
        validate_fn(candidate)
    return AgentRunResult(candidate=candidate, events=transport.events, raw_stdout="".join(transport.stdout_lines))
