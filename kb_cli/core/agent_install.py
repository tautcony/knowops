"""Install read-only skills and MCP configuration for project Agents."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, nullcontext
from enum import Enum
from importlib.util import find_spec
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile
from typing import Any

from kb_cli.core import agent_profiles
from kb_cli.core.cli_process import cli_command
from kb_cli.core.config import init_workspace
from kb_cli.core.envelope import KBError
from kb_cli.core.install import install_standalone, standalone_launcher
from kb_cli.core.lock import workspace_lock
from kb_cli.core.skills_release import (
    DEFAULT_SKILLS_DIR,
    list_packaged_agent_skills,
    release_agent_skills,
    sync_agents_md,
)


class InstallScope(str, Enum):
    PROJECT = "project"
    GLOBAL = "global"


def _project_path(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise KBError("AGENT_CONFIG_OUTSIDE_PROJECT", f"{path} points outside the project.")
    return path


def _mcp_connection(root: Path | None, launcher: Path | None) -> dict[str, Any]:
    launcher = launcher or standalone_launcher()
    command, *prefix = [str(launcher)] if launcher else cli_command()
    args = ["mcp", "--from-cwd"] if root is None else ["--root", str(root), "mcp"]
    return {"command": command, "args": [*prefix, *args]}


def _write_config(path: Path, content: str) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(staged.name)
    try:
        with staged:
            staged.write(content.encode("utf-8"))
        if path.exists():
            temp.chmod(S_IMODE(path.stat().st_mode))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def selected_profiles(agents: list[str]) -> dict[str, agent_profiles.AgentProfile]:
    profiles = agent_profiles.AGENT_PROFILES
    for agent in agents:
        if agent not in profiles:
            choices = ", ".join(profiles)
            raise KBError("INVALID_AGENT", f"Unknown Agent {agent!r}. Choose from {choices}.")
    return {agent: profiles[agent] for agent in agents}


def _resolve_kb_target(project: Path | None, kb_root: Path | None) -> Path | None:
    if kb_root is not None:
        return kb_root.resolve()
    if project is None:
        return None
    if (project / "kb-cli.yaml").is_file():
        return project
    sub_kbs = [
        d for d in sorted(project.iterdir())
        if d.is_dir() and not d.name.startswith(".") and (d / "kb-cli.yaml").is_file()
    ]
    if len(sub_kbs) == 1:
        return sub_kbs[0].resolve()
    return None


def install_project_agents(
    root: Path,
    agents: list[str],
    *,
    kb_root: Path | None = None,
    scope: InstallScope = InstallScope.PROJECT,
    install_cli: bool = False,
    progress_step: Callable[[str], AbstractContextManager[None]] | None = None,
) -> tuple[dict[str, Any], str]:
    """Install the selected Agents' query integrations for a project or user."""
    step = progress_step or (lambda _: nullcontext())
    plans: dict[str, agent_profiles.ConfigPlan] = {}
    pending: dict[str, str] = {}
    actions: dict[str, str] = {}
    project = root.resolve() if scope == InstallScope.PROJECT else None
    kb_target = _resolve_kb_target(project, kb_root)
    target = project if project is not None else Path.home().resolve()
    binary = None
    binary_note = None
    launcher = None

    profiles = selected_profiles(agents)
    if find_spec("mcp") is None:
        raise KBError("MCP_NOT_INSTALLED", "Install the MCP extra with pip install 'kb-cli[mcp]'.")
    if project is not None and not project.is_dir():
        raise KBError("INVALID_PROJECT", f"Project directory does not exist: {project}")
    if install_cli:
        with step("Place kb-cli in the command directory"):
            binary, binary_note = install_standalone()
            launcher = Path(binary["launcher"])

    with ExitStack() as stack:
        with step("Check project and Agent configuration"):
            lock_dir = target if project is not None else _project_path(target, ".agents")
            _project_path(target, (lock_dir / ".kb-cli.lock").relative_to(target).as_posix())
            stack.enter_context(workspace_lock(lock_dir, exclusive=True))
            connection = _mcp_connection(kb_target, launcher)
            for agent, profile in profiles.items():
                plan = profile.plan(project, connection)
                path = _project_path(project, str(plan.path)) if project is not None else plan.path
                exists = path.exists()
                existing = path.read_bytes().decode("utf-8") if exists else ""
                content = plan.render(existing)
                plans[agent] = plan
                if content != existing:
                    pending[agent] = content
                    actions[agent] = "updated" if exists else "created"
                else:
                    actions[agent] = "unchanged"
            _project_path(target, DEFAULT_SKILLS_DIR)
            for skill in list_packaged_agent_skills():
                _project_path(target, f"{DEFAULT_SKILLS_DIR}/{skill.name}/SKILL.md")
            initialized = False
            if project is not None:
                _project_path(project, "AGENTS.md")
            if kb_target is not None:
                initialized = not (kb_target / "kb-cli.yaml").is_file()
        if kb_target is not None:
            with step("Prepare knowledge base workspace"):
                if initialized:
                    init_workspace(kb_target, release_skills=False)
        with step("Install read-only query skills"):
            skills = release_agent_skills(target)
            agents_md = sync_agents_md(project, kb_root=kb_target) if project is not None else None
        for agent, plan in plans.items():
            with step(f"{profiles[agent].label}: {actions[agent].capitalize()} {plan.path}"):
                if agent in pending:
                    path = _project_path(project, str(plan.path)) if project is not None else plan.path
                    _write_config(path, pending[agent])

    skills_path = target / DEFAULT_SKILLS_DIR
    lines = [f"Query skills: {skills_path}"]
    if agents_md:
        lines.append(f"AGENTS.md: {agents_md.capitalize()} {target / 'AGENTS.md'}")
    if binary_note:
        lines.insert(0, binary_note)
    native: list[str] = []
    activation_notes: list[str] = []
    integrations: dict[str, dict[str, Any]] = {}
    for agent, plan in plans.items():
        label = profiles[agent].label
        lines.append(f"{label}: {actions[agent].capitalize()} {plan.path}")
        config = plan.path.relative_to(project).as_posix() if project is not None else str(plan.path)
        integration = {"config": config, "changed": agent in pending, "action": actions[agent]}
        if activation := plan.activation:
            integration["launch"] = activation.launch
            if activation.directory:
                integration["profile_directory"] = str(activation.directory)
                activation_notes.append(f"Copy the {label} profile to {activation.directory}.")
            activation_notes.append(f"Run {activation.launch} in the project.")
        else:
            native.append(label)
        integrations[agent] = integration
    if native:
        labels = ", ".join(native[:-1]) + f" and {native[-1]}" if len(native) > 1 else native[0]
        if project is not None:
            activation_notes.append(f"Restart {labels} in the project and trust it when prompted.")
        else:
            activation_notes.append(f"Restart {labels} in the project you want to query.")
    from kb_cli.core.paths import catalog_path

    next_steps = []
    if kb_target is None:
        next_steps.append("Run kb-cli init <kb_dir> to initialize a standalone knowledge base repository.")
    elif not catalog_path(kb_target).is_file():
        next_steps.append("Add a data source with kb-cli source add, then run kb-cli pipeline run --all.")
    next_steps.extend(activation_notes)
    return {
        "scope": scope.value,
        "root": str(target),
        "kb_root": str(kb_target) if kb_target is not None else None,
        "initialized": initialized,
        "skills": skills,
        "agents_md": agents_md,
        "agents": integrations,
        "binary": binary,
        "binary_note": binary_note,
        "next_steps": next_steps,
    }, "\n".join([*lines, "", "Next steps", *next_steps])
