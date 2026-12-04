"""Verification and readiness checks for Agent extraction profiles."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from kb_cli.core.envelope import KBError
from kb_cli.core.extraction.pi_adapter import build_pi_command, build_pi_prompt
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


def _probe_acp_live(resolved_bin: str, cwd: Path, prompt_text: str, timeout_sec: int = 20) -> tuple[bool, str]:
    proc = subprocess.Popen(
        [resolved_bin],
        cwd=str(cwd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(cwd), "mcpServers": []}},
        ]
        for req in reqs:
            proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()

        session_id = ""
        seen_ids: set[int] = set()
        while len(seen_ids) < 2:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("id") in (1, 2):
                if "error" in msg:
                    return False, str(msg["error"])
                seen_ids.add(int(msg["id"]))
                if msg["id"] == 2:
                    session_id = str((msg.get("result") or {}).get("sessionId") or "")

        if not session_id:
            return False, "ACP session/new did not return a sessionId."

        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        proc.stdin.close()
        out, err = proc.communicate(timeout=timeout_sec)
        for line in out.splitlines():
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("id") == 3:
                if "error" in msg:
                    return False, str(msg["error"])
                return True, "ACP initialize + session/prompt probe succeeded."
        return False, (err or out or "ACP probe exited without session/prompt response.").strip()[:300]
    except subprocess.TimeoutExpired:
        proc.kill()
        return False, f"ACP live probe timed out after {timeout_sec}s."
    finally:
        if proc.poll() is None:
            proc.kill()


def verify_extraction_profile(
    root: Path,
    *,
    profile_id: str,
    profile: dict[str, Any],
    probe_live: bool = False,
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
    resolved_bin = ""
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
        which_path = shutil.which(candidate_bin)
        if Path(candidate_bin).is_file():
            resolved_bin = str(Path(candidate_bin).resolve())
            agent_found = True
        elif which_path:
            resolved_bin = which_path
            agent_found = True

        if not agent_found:
            agent_check = {
                "status": "error",
                "agent": agent,
                "binary": candidate_bin,
                "message": f"未找到可执行文件 '{candidate_bin}'（请检查 PATH、{default_env} 或填写 Agent 二进制路径）。",
            }
        else:
            if agent == "pi":
                try:
                    ver_proc = subprocess.run([resolved_bin, "--version"], capture_output=True, text=True, timeout=5)
                    agent_version = (ver_proc.stdout or ver_proc.stderr or "").strip().splitlines()[0] if (ver_proc.stdout or ver_proc.stderr) else ""
                except Exception:
                    agent_version = ""
            agent_check = {
                "status": "ok",
                "agent": agent,
                "binary": resolved_bin,
                "version": agent_version,
                "message": f"Agent '{agent}' 可用：{resolved_bin}" + (f" (v{agent_version})" if agent_version else ""),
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

    # 3. Model availability check (+ optional live probe)
    available_models: list[dict[str, str]] = []
    live_probe_res: dict[str, Any] | None = None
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
                lm = subprocess.run([resolved_bin, "--list-models"], capture_output=True, text=True, timeout=10)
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

        if probe_live and agent_found:
            probe_cmd = build_pi_command(
                resolved_bin=resolved_bin,
                model=model,
                skill_files=skill_files,
                full_prompt='Reply with exact JSON only: {"ok": true}',
                provider=provider,
                thinking=thinking,
                system_prompt=system_prompt,
                no_tools=True,
            )
            try:
                p_run = subprocess.run(probe_cmd, cwd=str(root), capture_output=True, text=True, timeout=30)
                if p_run.returncode == 0:
                    live_probe_res = {"status": "ok", "message": "实弹探测成功：模型、系统提示词与 Skill 参数均被 Pi 正常接受并返回响应。"}
                else:
                    err_txt = (p_run.stderr or p_run.stdout or f"exit {p_run.returncode}").strip()[:300]
                    live_probe_res = {"status": "error", "message": f"实弹探测失败：{err_txt}"}
                    model_check["status"] = "error"
                    model_check["message"] = live_probe_res["message"]
            except subprocess.TimeoutExpired:
                live_probe_res = {"status": "error", "message": "实弹探测超时（30s）。"}
                model_check["status"] = "error"
                model_check["message"] = live_probe_res["message"]
    else:
        model_check = {
            "status": "ok",
            "model": model,
            "provider": provider,
            "message": f"ACP 模式已配置模型提示 '{model}'（由 ACP 服务端路由）。",
        }
        if probe_live and agent_found:
            sys_prefix = f"[System Prompt]\n{system_prompt}\n\n" if system_prompt else ""
            ok_acp, msg_acp = _probe_acp_live(resolved_bin, root, sys_prefix + "Reply with OK.")
            live_probe_res = {"status": "ok" if ok_acp else "error", "message": msg_acp}
            if not ok_acp:
                model_check["status"] = "error"
                model_check["message"] = msg_acp

    if live_probe_res is not None:
        model_check["live_probe"] = live_probe_res

    # 4. System prompt & startup prompt injection preview
    rendered_prompt = build_pi_prompt(root / "<snapshot_dir>", prompt)
    if agent == "acp":
        sys_prefix = f"[System Prompt]\n{system_prompt}\n\n" if system_prompt else ""
        preview_cmd = [resolved_bin or "pi-acp", "(stdio JSON-RPC: initialize -> session/new -> session/prompt)"]
        rendered_full = sys_prefix + rendered_prompt + f"\nModel hint: {model}"
        injection_mode = "ACP session/prompt 前置注入"
    else:
        preview_cmd = build_pi_command(
            resolved_bin=resolved_bin or "pi",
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

    command_str = " ".join(shlex.quote(part) for part in preview_cmd[:-1]) + (
        f" {shlex.quote('<rendered_prompt>')}" if agent == "pi" else ""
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
        "probe_live": probe_live,
        "checks": checks,
        "available_models": available_models,
    }
