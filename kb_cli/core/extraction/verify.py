"""Verification and readiness checks for Agent extraction profiles."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
from pathlib import Path
from typing import Any

from kb_cli.core.envelope import KBError
from kb_cli.core.extraction.pi_adapter import (
    _build_acp_skill_section,
    build_pi_command,
    build_pi_prompt,
    resolve_agent_command,
)
from kb_cli.core.extraction.profiles import resolve_skill_dir


def _parse_pi_list_models(stdout: str) -> list[dict[str, str]]:
    models: list[dict[str, str]] = []
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("provider "):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        models.append(
            {
                "provider": parts[0],
                "model": parts[1],
                "context": parts[2] if len(parts) > 2 else "",
                "max_out": parts[3] if len(parts) > 3 else "",
                "thinking": parts[4] if len(parts) > 4 else "",
                "images": parts[5] if len(parts) > 5 else "",
            }
        )
    return models


def _fetch_acp_models(
    resolved_cmd: list[str],
    cwd: Path,
    env_overrides: dict[str, str],
    timeout_sec: float = 20.0,
) -> tuple[list[dict[str, str]], str]:
    """Perform lightweight ACP initialize -> session/new to read model options/availableModels."""
    run_env = os.environ.copy()
    run_env.update(env_overrides)
    run_env.pop("PI_NO_PROJECT_CONFIG", None)
    resolved_cwd = cwd.resolve()
    try:
        proc = subprocess.Popen(
            resolved_cmd,
            cwd=str(resolved_cwd),
            env=run_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except Exception as exc:
        return [], str(exc)[:200]

    sess_result: dict[str, Any] | None = None
    err_msg = ""
    init_done = threading.Event()
    sess_done = threading.Event()

    def _read_out() -> None:
        nonlocal sess_result, err_msg
        if proc.stdout is None:
            init_done.set()
            sess_done.set()
            return
        for raw in proc.stdout:
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == 1:
                if "error" in msg:
                    err_msg = str((msg["error"] or {}).get("message") or msg["error"])[:200]
                    init_done.set()
                    sess_done.set()
                    return
                init_done.set()
            elif msg.get("id") == 2:
                if "error" in msg:
                    err_msg = str((msg["error"] or {}).get("message") or msg["error"])[:200]
                else:
                    sess_result = msg.get("result") or {}
                sess_done.set()
                return
        init_done.set()
        sess_done.set()

    t = threading.Thread(target=_read_out, daemon=True)
    t.start()
    try:
        if proc.stdin is not None:
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}})
                + "\n"
            )
            proc.stdin.flush()
        if not init_done.wait(timeout=timeout_sec):
            return [], f"ACP initialize timed out after {int(timeout_sec)}s"
        if err_msg:
            return [], err_msg
        if proc.stdin is not None:
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(resolved_cwd), "mcpServers": []}})
                + "\n"
            )
            proc.stdin.flush()
        if not sess_done.wait(timeout=timeout_sec):
            return [], f"ACP session/new timed out after {int(timeout_sec)}s"
    except Exception as exc:
        return [], str(exc)[:200]
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
        except Exception:
            pass
        t.join(timeout=1.0)

    if err_msg or not isinstance(sess_result, dict):
        return [], err_msg or "ACP session/new returned no result"

    models: list[dict[str, str]] = []
    seen_values: set[str] = set()

    def _add_model(val: str, name: str = "") -> None:
        val = val.strip()
        if not val or val in seen_values:
            return
        seen_values.add(val)
        prov = ""
        mod = val
        if val.startswith("[") and val.endswith("]"):
            try:
                arr = json.loads(val)
                if isinstance(arr, list) and len(arr) >= 2:
                    prov = str(arr[0] or "").strip()
                    mod = str(arr[1] or "").strip()
            except Exception:
                pass
        elif "/" in val:
            prov, mod = val.split("/", 1)
        models.append({"provider": prov, "model": mod, "value": val, "name": name or mod})

    # 1. ACP configOptions (flat options e.g. pi-acp, or grouped options e.g. dsh --profile acp)
    for opt in sess_result.get("configOptions") or []:
        if not isinstance(opt, dict):
            continue
        if opt.get("id") != "model" and opt.get("category") != "model":
            continue
        for entry in opt.get("options") or []:
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("options"), list):
                group_name = str(entry.get("group") or "").strip()
                for sub in entry["options"]:
                    if isinstance(sub, dict):
                        sub_val = str(sub.get("value") or "")
                        sub_name = str(sub.get("name") or "")
                        _add_model(sub_val, f"{group_name}: {sub_name}" if group_name and sub_name else sub_name)
            else:
                _add_model(str(entry.get("value") or ""), str(entry.get("name") or ""))

    # 2. ACP models.availableModels (e.g. codex-acp)
    raw_models = sess_result.get("models")
    if isinstance(raw_models, dict):
        for am in raw_models.get("availableModels") or []:
            if isinstance(am, dict):
                _add_model(str(am.get("modelId") or am.get("id") or ""), str(am.get("name") or ""))

    return models, ""


def verify_extraction_profile(
    root: Path,
    *,
    profile_id: str,
    profile: dict[str, Any],
) -> dict[str, Any]:
    """Verify agent binary, model availability, skill loading, and prompt injection for an extraction profile."""
    agent = str(profile.get("agent") or "pi").strip().lower()
    agent_bin = str(profile.get("agent_bin") or "").strip()
    provider = str(profile.get("provider") or "").strip()
    model = str(profile.get("model") or "").strip()
    thinking = str(profile.get("thinking") or "").strip()
    tools = str(profile.get("tools") or "").strip()
    system_prompt = str(profile.get("system_prompt") or "").strip()
    prompt = str(profile.get("prompt") or profile.get("startup_prompt") or "").strip()
    skill_ids = [str(s).strip() for s in (profile.get("skills") or []) if str(s).strip()]

    # 1. Agent availability check
    resolved_cmd: list[str] = []
    resolved_bin = ""
    env_overrides: dict[str, str] = {}
    agent_found = False
    agent_version = ""
    if agent not in ("pi", "acp"):
        agent_check: dict[str, Any] = {
            "status": "error",
            "agent": agent,
            "message": f"不支持的 Agent 类型 '{agent}'，必须为 'pi' 或 'acp'。",
        }
    else:
        default_env = "KB_ACP_BIN" if agent == "acp" else "KB_PI_BIN"
        default_cmd = "pi-acp" if agent == "acp" else "pi"
        candidate_bin = agent_bin or os.environ.get(default_env) or default_cmd
        resolved = resolve_agent_command(candidate_bin)
        if resolved is not None:
            resolved_cmd, resolved_bin, env_overrides = resolved
            agent_found = True

        if not agent_found:
            agent_check = {
                "status": "error",
                "agent": agent,
                "binary": candidate_bin,
                "message": f"未找到可执行文件 '{candidate_bin}'（请检查 PATH、{default_env} 或填写 Agent 启动命令）。",
            }
        else:
            run_env = os.environ.copy()
            run_env.update(env_overrides)
            if agent == "pi":
                try:
                    ver_proc = subprocess.run([*resolved_cmd, "--version"], env=run_env, capture_output=True, text=True, timeout=5)
                    agent_version = (ver_proc.stdout or ver_proc.stderr or "").strip().splitlines()[0] if (ver_proc.stdout or ver_proc.stderr) else ""
                except Exception:
                    agent_version = ""
            env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env_overrides.items())
            cmd_display = " ".join(shlex.quote(c) for c in resolved_cmd)
            full_display = f"{env_prefix} {cmd_display}".strip()
            agent_check = {
                "status": "ok",
                "agent": agent,
                "binary": resolved_bin,
                "command": resolved_cmd,
                "env": env_overrides,
                "version": agent_version,
                "message": f"Agent '{agent}' 可用：{full_display}" + (f" (v{agent_version})" if agent_version else ""),
            }

    # 2. Skill loading check (needed before live probe so --skill can be verified)
    loaded_skills: list[dict[str, Any]] = []
    missing_skills: list[str] = []
    skill_files: list[Path] = []
    ws_skills_root = (root / "skills" / "extraction").resolve()
    for sid in skill_ids:
        try:
            sdir = resolve_skill_dir(root, sid)
            skill_md = sdir / "SKILL.md"
            content = skill_md.read_text(encoding="utf-8")
            is_ws = str(sdir.resolve()).startswith(str(ws_skills_root))
            loaded_skills.append(
                {
                    "skill_id": sid,
                    "source": "workspace" if is_ws else "builtin",
                    "path": str(skill_md),
                    "bytes": len(content.encode("utf-8")),
                    "lines": len(content.splitlines()),
                }
            )
            skill_files.append(skill_md)
        except KBError:
            missing_skills.append(sid)

    if missing_skills:
        skills_check: dict[str, Any] = {
            "status": "error",
            "loaded": loaded_skills,
            "missing": missing_skills,
            "message": f"以下 Skill 未找到 SKILL.md：{', '.join(missing_skills)}",
        }
    elif not loaded_skills:
        skills_check = {
            "status": "warning",
            "loaded": [],
            "missing": [],
            "message": "当前未配置 Skill（建议至少绑定 extract-project-knowledge）。",
        }
    else:
        skills_check = {
            "status": "ok",
            "loaded": loaded_skills,
            "missing": [],
            "message": f"已解析并可加载 {len(loaded_skills)} 个 Skill。",
        }

    # 3. Model availability check
    available_models: list[dict[str, str]] = []
    if not model:
        model_check: dict[str, Any] = {
            "status": "error",
            "model": model,
            "provider": provider,
            "message": "Model 不能为空。",
        }
    elif agent == "pi":
        matched_model: dict[str, str] | None = None
        list_err = ""
        if agent_found:
            try:
                run_env = os.environ.copy()
                run_env.update(env_overrides)
                lm = subprocess.run([*resolved_cmd, "--list-models"], env=run_env, capture_output=True, text=True, timeout=10)
                if lm.returncode == 0:
                    available_models = _parse_pi_list_models(lm.stdout or "")
                    for item in available_models:
                        full_name = f"{item['provider']}/{item['model']}"
                        if provider:
                            if item["provider"] == provider and (item["model"] == model or full_name == model):
                                matched_model = item
                                break
                        elif item["model"] == model or full_name == model:
                            matched_model = item
                            break
                else:
                    list_err = (lm.stderr or lm.stdout or f"exit {lm.returncode}").strip()[:200]
            except Exception as exc:
                list_err = str(exc)[:200]

        if not agent_found:
            model_check = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": "Agent 不可用，跳过模型列表检查。",
            }
        elif matched_model is not None:
            model_check = {
                "status": "ok",
                "model": model,
                "provider": matched_model["provider"],
                "matched": matched_model,
                "message": (
                    f"模型已注册：{matched_model['provider']}/{matched_model['model']}"
                    + (f" (context={matched_model['context']}, thinking={matched_model['thinking']})" if matched_model.get("context") else "")
                ),
            }
        else:
            avail_names = [f"{m['provider']}/{m['model']}" for m in available_models[:10]]
            hint = f"可用模型: {', '.join(avail_names)}" if avail_names else (list_err or "未从 pi --list-models 读取到模型")
            model_check = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": f"未在 pi --list-models 中精确匹配 '{model}'（{hint}）。",
            }
    else:
        acp_matched: dict[str, str] | None = None
        acp_err = ""
        if agent_found:
            available_models, acp_err = _fetch_acp_models(resolved_cmd, root, env_overrides)
            for item in available_models:
                full_name = f"{item['provider']}/{item['model']}" if item["provider"] else item["model"]
                if provider:
                    if item["provider"] == provider and (item["model"] == model or full_name == model):
                        acp_matched = item
                        break
                elif item["model"] == model or full_name == model or item.get("value") == model:
                    acp_matched = item
                    break

        if not agent_found:
            model_check = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": "Agent 不可用，跳过 ACP 模型列表检查。",
            }
        elif acp_matched is not None:
            matched_label = f"{acp_matched['provider']}/{acp_matched['model']}" if acp_matched["provider"] else acp_matched["model"]
            model_check = {
                "status": "ok",
                "model": model,
                "provider": acp_matched["provider"],
                "matched": acp_matched,
                "message": f"ACP 模型可用：{matched_label}",
            }
        elif available_models:
            avail_names = [
                f"{m['provider']}/{m['model']}" if m["provider"] else m["model"]
                for m in available_models[:10]
            ]
            model_check = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": f"未在 ACP 模型列表中精确匹配 '{model}'（可选: {', '.join(avail_names)}）。",
            }
        else:
            note = f"（未获取到模型列表: {acp_err}）" if acp_err else "（由 ACP 服务端路由）"
            model_check = {
                "status": "ok",
                "model": model,
                "provider": provider,
                "message": f"ACP 模式已配置模型提示 '{model}'{note}。",
            }

    # 4. System prompt & startup prompt injection preview
    rendered_prompt = build_pi_prompt(root / "<snapshot_dir>", prompt)
    if agent == "acp":
        sys_prefix = f"[System Prompt]\n{system_prompt}\n\n" if system_prompt else ""
        skill_section = _build_acp_skill_section(skill_files)
        skill_block = f"\n\n{skill_section}" if skill_section else ""
        preview_cmd = [
            *(resolved_cmd or ["pi-acp"]),
            "(stdio JSON-RPC: initialize -> session/new -> session/set_config_option[model/thought_level] -> session/prompt)",
        ]
        rendered_full = sys_prefix + rendered_prompt + f"\nModel hint: {model}{skill_block}"
        injection_mode = "ACP session/prompt 内联注入（快照写入 .agents/skills）"
    else:
        preview_cmd = build_pi_command(
            resolved_bin=resolved_cmd or "pi",
            model=model or "<model>",
            skill_files=skill_files,
            full_prompt=rendered_prompt,
            provider=provider,
            thinking=thinking,
            system_prompt=system_prompt,
            tools=tools,
        )
        rendered_full = rendered_prompt
        injection_mode = "--append-system-prompt 参数注入"

    command_str = (
        " ".join(shlex.quote(part) for part in preview_cmd)
        if agent == "acp"
        else (" ".join(shlex.quote(part) for part in preview_cmd[:-1]) + f" {shlex.quote('<rendered_prompt>')}")
    )
    prompts_check: dict[str, Any] = {
        "status": "ok" if (system_prompt or prompt) else "info",
        "system_prompt_injected": bool(system_prompt),
        "system_prompt_chars": len(system_prompt),
        "startup_prompt_chars": len(prompt),
        "injection_mode": injection_mode,
        "command_preview": command_str,
        "rendered_prompt_preview": rendered_full[:1500],
        "message": (
            f"系统提示词{'已注入 (' + str(len(system_prompt)) + ' 字符, ' + injection_mode + ')' if system_prompt else '未设置（将使用 Agent 默认系统提示词）'}"
            f"；任务启动提示词 {len(prompt)} 字符。"
        ),
    }

    checks = {
        "agent": agent_check,
        "model": model_check,
        "skills": skills_check,
        "prompts": prompts_check,
    }
    overall_ok = all(c["status"] != "error" for c in checks.values())
    return {
        "profile_id": profile_id,
        "ok": overall_ok,
        "checks": checks,
        "available_models": available_models,
    }
