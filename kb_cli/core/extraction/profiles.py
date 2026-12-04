"""Extraction profile resolution, skill snapshotting, and profile_version fingerprinting."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.envelope import EXIT_ERROR, KBError


@dataclass
class ResolvedProfile:
    profile_id: str
    agent: str
    model: str
    prompt: str
    skills: list[str]
    timeout_sec: int
    max_attempts: int
    max_concurrency: int
    agent_bin: str = ""
    provider: str = ""
    thinking: str = ""
    system_prompt: str = ""
    tools: str = ""
    skill_paths: dict[str, Path] = field(default_factory=dict)
    profile_version: str = ""


def _builtin_skills_root() -> Path:
    packaged = Path(__file__).resolve().parent.parent.parent / "resources" / "skills" / "extraction"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parent.parent.parent.parent / "skills" / "extraction"


def resolve_skill_dir(root: Path, skill_id: str) -> Path:
    """Resolve skills/extraction/<skill_id>/ from workspace first, then repo built-in skills."""
    ws_dir = root / "skills" / "extraction" / skill_id
    if (ws_dir / "SKILL.md").is_file():
        return ws_dir
    builtin_dir = _builtin_skills_root() / skill_id
    if (builtin_dir / "SKILL.md").is_file():
        return builtin_dir
    raise KBError(
        code="SKILL_NOT_FOUND",
        message=f"Extraction skill '{skill_id}' not found in skills/extraction/{skill_id}/SKILL.md.",
        exit_code=EXIT_ERROR,
    )


def get_extraction_config(root: Path) -> dict[str, Any]:
    cfg = load_config(root)
    enh = cfg.get("extraction") or {}
    if not isinstance(enh, dict):
        return {"max_concurrent_jobs": 1, "profiles": {}}
    enh.setdefault("max_concurrent_jobs", 1)
    enh.setdefault("profiles", {})
    return enh


def resolve_profile_id_for_doc(
    root: Path,
    *,
    category: str,
    scenario: str,
    explicit_profile: str | None = None,
) -> str | None:
    """Resolve profile_id: explicit --profile overrides taxonomy extraction_profile."""
    if explicit_profile:
        return explicit_profile
    taxonomy = load_taxonomy(root)
    scn_cfg = (
        (taxonomy.get("categories") or {})
        .get(category, {})
        .get("scenarios", {})
        .get(scenario, {})
    )
    bound = scn_cfg.get("extraction_profile")
    return str(bound).strip() if bound else None


def resolve_profile(
    root: Path,
    *,
    category: str,
    scenario: str,
    explicit_profile: str | None = None,
) -> ResolvedProfile | None:
    """Resolve full extraction profile & compute deterministic profile_version SHA-256."""
    profile_id = resolve_profile_id_for_doc(
        root, category=category, scenario=scenario, explicit_profile=explicit_profile
    )
    if not profile_id:
        return None

    enh = get_extraction_config(root)
    profiles = enh.get("profiles") or {}
    raw = profiles.get(profile_id)
    if not isinstance(raw, dict):
        raise KBError(
            code="PROFILE_NOT_FOUND",
            message=f"Extraction profile '{profile_id}' is not defined in kb-cli.yaml.",
            exit_code=EXIT_ERROR,
        )

    agent = str(raw.get("agent") or "pi").strip() or "pi"
    agent_bin = str(raw.get("agent_bin") or "").strip()
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "openai/gpt-4o-mini").strip()
    thinking = str(raw.get("thinking") or "").strip()
    system_prompt = str(raw.get("system_prompt") or "").strip()
    prompt = str(raw.get("prompt") or raw.get("startup_prompt") or "").strip()
    tools = str(raw.get("tools") or "").strip()
    skills = [str(s) for s in (raw.get("skills") or [])]
    timeout_sec = int(raw.get("timeout_sec") or 1800)
    max_attempts = int(raw.get("max_attempts") or 3)
    max_concurrency = int(raw.get("max_concurrency") or enh.get("max_concurrent_jobs") or 1)

    skill_paths: dict[str, Path] = {}
    h = hashlib.sha256()
    h.update(
        json.dumps(
            {
                "profile_id": profile_id,
                "agent": agent,
                "agent_bin": agent_bin,
                "provider": provider,
                "model": model,
                "thinking": thinking,
                "system_prompt": system_prompt,
                "prompt": prompt,
                "tools": tools,
                "skills": skills,
                "timeout_sec": timeout_sec,
                "max_attempts": max_attempts,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    )
    for sid in skills:
        sdir = resolve_skill_dir(root, sid)
        skill_paths[sid] = sdir
        for fpath in sorted(p for p in sdir.rglob("*") if p.is_file()):
            rel = fpath.relative_to(sdir).as_posix()
            h.update(f"|{sid}/{rel}|".encode("utf-8"))
            h.update(fpath.read_bytes())

    return ResolvedProfile(
        profile_id=profile_id,
        agent=agent,
        model=model,
        prompt=prompt,
        skills=skills,
        timeout_sec=timeout_sec,
        max_attempts=max_attempts,
        max_concurrency=max_concurrency,
        agent_bin=agent_bin,
        provider=provider,
        thinking=thinking,
        system_prompt=system_prompt,
        tools=tools,
        skill_paths=skill_paths,
        profile_version=f"sha256:{h.hexdigest()}",
    )


def snapshot_profile_to_dir(profile: ResolvedProfile, dest_dir: Path) -> list[Path]:
    """Copy profile config and skill directories into job snapshot dir (.agents/skills, .pi/skills, skills).

    Returns snapped SKILL.md paths under .agents/skills/.
    """
    snapped_skill_files: list[Path] = []
    for rel_root in (".agents/skills", ".pi/skills", "skills"):
        skills_dest = dest_dir / rel_root
        skills_dest.mkdir(parents=True, exist_ok=True)
        for sid in profile.skills:
            src_dir = profile.skill_paths[sid]
            dst_dir = skills_dest / sid
            if dst_dir.exists():
                shutil.rmtree(dst_dir)
            shutil.copytree(src_dir, dst_dir)
            if rel_root == ".agents/skills":
                snapped_skill_files.append(dst_dir / "SKILL.md")

    profile_meta = {
        "profile_id": profile.profile_id,
        "profile_version": profile.profile_version,
        "agent": profile.agent,
        "agent_bin": profile.agent_bin,
        "provider": profile.provider,
        "model": profile.model,
        "thinking": profile.thinking,
        "system_prompt": profile.system_prompt,
        "prompt": profile.prompt,
        "tools": profile.tools,
        "skills": profile.skills,
        "timeout_sec": profile.timeout_sec,
        "max_attempts": profile.max_attempts,
        "max_concurrency": profile.max_concurrency,
    }
    (dest_dir / "profile.json").write_text(
        json.dumps(profile_meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return snapped_skill_files
