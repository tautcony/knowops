"""Verification and readiness checks for Agent extraction profiles."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

from kb_cli.core.envelope import KBError
from kb_cli.core.extraction.acp_client import (
    AcpSessionCapabilities,
    build_acp_skill_section,
    match_acp_model,
    probe_acp_capabilities,
)
from kb_cli.core.extraction.agent_adapter import (
    build_extraction_prompt,
    build_pi_cli_command,
    resolve_agent_command,
)
from kb_cli.core.extraction.icode_adapter import DEFAULT_ICODE_AGENT, build_icode_cli_command
from kb_cli.core.extraction.profiles import resolve_profile_skills, resolve_skill_dir


def _parse_icode_model_list(stdout: str) -> list[dict[str, str]]:
    """Flatten ``icode model list --json`` into the shared available_models shape."""
    try:
        payload = json.loads(stdout or "{}")
    except Exception:
        return []
    raw_models = payload.get("models") if isinstance(payload, dict) else payload
    if not isinstance(raw_models, list):
        return []
    models: list[dict[str, str]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            continue
        models.append(
            {
                "provider": "",
                "model": name,
                "id": str(item.get("id") or ""),
                "model_id": str(item.get("modelId") or ""),
                "context": str(item.get("maxContextTokens") or ""),
                "active": "yes" if item.get("active") else "",
            }
        )
    return models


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


def verify_extraction_profile(
    root: Path,
    *,
    profile_id: str,
    profile: dict[str, Any],
) -> dict[str, Any]:
    """Verify agent binary, model availability, skill loading, and prompt injection for an extraction profile."""
    from kb_cli.core.paths import data_root

    cwd = data_root(root)
    agent = str(profile.get("agent") or "acp").strip().lower()
    agent_bin = str(profile.get("agent_bin") or "").strip()
    agent_profile = str(profile.get("agent_profile") or "").strip()
    provider = str(profile.get("provider") or "").strip()
    model = str(profile.get("model") or "").strip()
    thinking = str(profile.get("thinking") or "").strip()
    tools = str(profile.get("tools") or "").strip()
    system_prompt = str(profile.get("system_prompt") or "").strip()
    prompt = str(profile.get("prompt") or "").strip()
    skill_ids = resolve_profile_skills(profile.get("skills"))

    # 1. Agent availability check
    resolved_cmd: list[str] = []
    resolved_bin = ""
    env_overrides: dict[str, str] = {}
    agent_found = False
    agent_version = ""
    if agent not in ("pi", "acp", "icode"):
        agent_check: dict[str, Any] = {
            "status": "error",
            "agent": agent,
            "message": f"不支持的 Agent 类型 '{agent}'，必须为 'pi'、'acp' 或 'icode'。",
        }
    else:
        default_env = {"acp": "KB_ACP_BIN", "pi": "KB_PI_BIN", "icode": "KB_ICODE_BIN"}[agent]
        default_cmd = {"acp": "pi-acp", "pi": "pi", "icode": "icode"}[agent]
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
            if agent in ("pi", "icode"):
                try:
                    ver_proc = subprocess.run([*resolved_cmd, "--version"], cwd=cwd, env=run_env, capture_output=True, text=True, timeout=5)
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
    acp_caps: AcpSessionCapabilities | None = None
    if not model:
        if agent == "icode":
            model_check: dict[str, Any] = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": "未配置 Model：iCode CLI 将使用其当前激活的模型档案（可用 id 或名称指定）。",
            }
        else:
            model_check = {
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
                lm = subprocess.run([*resolved_cmd, "--list-models"], cwd=cwd, env=run_env, capture_output=True, text=True, timeout=10)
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
    elif agent == "icode":
        icode_matched: dict[str, str] | None = None
        icode_err = ""
        if agent_found:
            try:
                run_env = os.environ.copy()
                run_env.update(env_overrides)
                lm = subprocess.run(
                    [*resolved_cmd, "model", "list", "--json"],
                    cwd=cwd,
                    env=run_env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if lm.returncode == 0:
                    available_models = _parse_icode_model_list(lm.stdout or "")
                else:
                    icode_err = (lm.stderr or lm.stdout or f"exit {lm.returncode}").strip()[:200]
            except Exception as exc:
                icode_err = str(exc)[:200]
            wanted = model.lower()
            for item in available_models:
                keys = {item.get("model", ""), item.get("id", ""), item.get("model_id", "")}
                if wanted in {k.lower() for k in keys if k}:
                    icode_matched = item
                    break

        if not agent_found:
            model_check = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": "Agent 不可用，跳过 iCode 模型列表检查。",
            }
        elif icode_matched is not None:
            label = icode_matched["model"] + (f" ({icode_matched['id']})" if icode_matched.get("id") else "")
            model_check = {
                "status": "ok",
                "model": model,
                "provider": "",
                "matched": icode_matched,
                "message": (
                    f"iCode 模型档案已注册：{label}"
                    + (f" (context={icode_matched['context']})" if icode_matched.get("context") else "")
                ),
            }
        elif available_models:
            avail_names = [m["model"] for m in available_models[:10]]
            model_check = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": (
                    f"未在 iCode 模型档案中精确匹配 '{model}'（可选: {', '.join(avail_names)}）。"
                    "请填写 iCode `model list` 中的档案 id 或名称。"
                ),
            }
        else:
            note = f"（未获取到模型列表: {icode_err}）" if icode_err else ""
            model_check = {
                "status": "ok",
                "model": model,
                "provider": provider,
                "message": f"iCode 将以模型档案提示 '{model}' 运行{note}。",
            }
    else:
        acp_err = ""
        acp_matched = None
        if agent_found:
            acp_caps, acp_err = probe_acp_capabilities(resolved_cmd, cwd, env_overrides)
            if acp_caps is not None:
                available_models = [m.to_dict() for m in acp_caps.models]
                acp_matched = match_acp_model(acp_caps, model, provider)

        if not agent_found:
            model_check = {
                "status": "warning",
                "model": model,
                "provider": provider,
                "message": "Agent 不可用，跳过 ACP 模型列表检查。",
            }
        elif acp_matched is not None:
            matched_label = f"{acp_matched.provider}/{acp_matched.model}" if acp_matched.provider else acp_matched.model
            model_check = {
                "status": "ok",
                "model": model,
                "provider": acp_matched.provider,
                "matched": acp_matched.to_dict(),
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
    rendered_prompt = build_extraction_prompt(root / ".kb-cli" / "extract" / "<job_id>", prompt)
    sys_prefix = f"[System Prompt]\n{system_prompt}\n\n" if system_prompt else ""
    if agent == "acp":
        skill_section = build_acp_skill_section(skill_files)
        skill_block = f"\n\n{skill_section}" if skill_section else ""
        thought_id = acp_caps.thought_config_id if acp_caps and acp_caps.thought_config_id else "thought_level"
        model_step = (
            "session/set_model"
            if (acp_caps and any(m.setter_kind == "session_model" for m in acp_caps.models))
            else "session/set_config_option[model]"
        )
        preview_cmd = [
            *(resolved_cmd or ["pi-acp"]),
            f"(stdio JSON-RPC: initialize -> session/new -> {model_step} / {thought_id} -> session/prompt)",
        ]
        rendered_full = sys_prefix + rendered_prompt + f"\nModel hint: {model}{skill_block}"
        injection_mode = "ACP session/prompt 内联注入（快照写入 .agents/skills）"
    elif agent == "icode":
        preview_cmd = build_icode_cli_command(
            resolved_bin=resolved_cmd or "icode",
            agent_profile=agent_profile or DEFAULT_ICODE_AGENT,
            model=model,
            workdir="<snapshot_dir>",
            prompt_file="<agent_prompt.txt>",
        )
        skill_hint = (
            "\n\nSkills available in this workspace: "
            + ", ".join(f".agents/skills/{sid}/SKILL.md" for sid in skill_ids)
            if skill_ids
            else ""
        )
        rendered_full = sys_prefix + rendered_prompt + skill_hint
        injection_mode = "icode run -t 提示词文件（workdir=快照目录，.agents/skills 自动加载）"
    else:
        preview_cmd = build_pi_cli_command(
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

    if agent == "acp":
        command_str = " ".join(shlex.quote(part) for part in preview_cmd)
    elif agent == "icode":
        command_str = " ".join(shlex.quote(part) for part in preview_cmd)
    else:
        command_str = " ".join(shlex.quote(part) for part in preview_cmd[:-1]) + f" {shlex.quote('<rendered_prompt>')}"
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
