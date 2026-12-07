"""Declarative project MCP profiles and host-specific configuration."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import tomlkit
import yaml
from tomlkit.exceptions import TOMLKitError

from kb_cli.core.envelope import KBError
from kb_cli.core.skills_release import DEFAULT_SKILLS_DIR


@dataclass(frozen=True)
class ProfileActivation:
    directory: Path | None
    launch: str


@dataclass(frozen=True)
class ConfigPlan:
    path: Path
    render: Callable[[str], str]
    activation: ProfileActivation | None = None


@dataclass(frozen=True)
class AgentProfile:
    label: str
    config: str | Callable[[Path | None, dict[str, Any]], ConfigPlan]
    user_dir: str | Callable[[], Path] | None = None
    user_dir_env: str | None = None
    server_key: str = "mcpServers"
    server_options: tuple[tuple[str, object], ...] = ()
    hint: str = ""

    def user_config_dir(self) -> Path | None:
        override = os.environ.get(self.user_dir_env, "").strip() if self.user_dir_env else ""
        if override:
            return Path(override).expanduser().absolute()
        if callable(self.user_dir):
            return self.user_dir()
        if self.user_dir is not None:
            return Path.home() / self.user_dir
        return None

    def detected(self, agent_id: str) -> bool:
        config_dir = self.user_config_dir()
        return bool(shutil.which(agent_id) or (config_dir is not None and config_dir.is_dir()))

    def plan(self, root: Path | None, connection: dict[str, Any]) -> ConfigPlan:
        if callable(self.config):
            return self.config(root, connection)
        if root is None:
            config_dir = self.user_config_dir()
            if config_dir is None:
                raise KBError("AGENT_SCOPE_UNSUPPORTED", f"{self.label} does not support all-projects installation.")
            path = config_dir / Path(self.config).name
        else:
            path = root / self.config
        entry = {**connection, **dict(self.server_options)}
        return ConfigPlan(
            path=path,
            render=lambda existing: _merge_mcp(path, existing, self.server_key, entry),
        )


def _merge_mcp(path: Path, existing: str, server_key: str, entry: dict[str, Any]) -> str:
    is_toml = path.suffix == ".toml"
    try:
        if is_toml:
            config = tomlkit.parse(existing)
        else:
            config = json.loads(existing) if existing else {}
        if not isinstance(config, MutableMapping):
            raise ValueError("Expected a configuration object.")
        if server_key not in config:
            config[server_key] = tomlkit.table() if is_toml else {}
        servers = config[server_key]
        if not isinstance(servers, MutableMapping):
            raise ValueError(f"Expected {server_key} to be a configuration object.")
        if servers.get("kb-cli") == entry:
            return existing
        servers["kb-cli"] = entry
        if is_toml:
            return tomlkit.dumps(config)
        return json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    except (TOMLKitError, ValueError, TypeError) as exc:
        raise KBError("INVALID_AGENT_CONFIG", f"Cannot update {path}: {exc}") from exc


def _icode_user_dir() -> Path:
    if sys.platform == "win32":
        roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return roaming / "chrys"
    return Path.home() / ".chrys"


def _icode_config(root: Path | None, connection: dict[str, Any]) -> ConfigPlan:
    user_profiles = _icode_user_dir() / "agents"
    if root is None:
        profile_id = hashlib.sha256(b"kb-cli-global").hexdigest()[:12]
        name = "kb-cli-global"
        label = "KB CLI"
        profiles_dir = user_profiles
        skills_dir = Path.home() / DEFAULT_SKILLS_DIR
    else:
        profile_id = hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
        name = f"kb-cli-{profile_id}"
        label = f"KB CLI ({root.name})"
        profiles_dir = root / ".chrys" / "agents"
        skills_dir = root / DEFAULT_SKILLS_DIR
    content = yaml.safe_dump(
        {
            "name": name,
            "id": profile_id,
            "display_name": label,
            "instructions": "Use the KB CLI skills and MCP tools to answer questions about the active project's knowledge base.",
            "tools": {"mcp": [{"name": "kb-cli", "transport": "stdio", **connection}]},
            "skills": {"paths": [str(skills_dir)]},
        },
        allow_unicode=True,
        sort_keys=False,
    )
    return ConfigPlan(
        path=profiles_dir / f"{name}.yaml",
        render=lambda _: content,
        activation=ProfileActivation(user_profiles if root is not None else None, f"icode --agent {name}"),
    )


AGENT_PROFILES: Mapping[str, AgentProfile] = MappingProxyType(
    {
        "codex": AgentProfile(
            "Codex",
            ".codex/config.toml",
            user_dir=".codex",
            user_dir_env="CODEX_HOME",
            server_key="mcp_servers",
        ),
        "pi": AgentProfile(
            "Pi",
            ".pi/mcp.json",
            user_dir=".pi/agent",
            user_dir_env="PI_CODING_AGENT_DIR",
            server_options=(("exposure", "direct"),),
        ),
        "icode": AgentProfile("iCode", _icode_config, user_dir=_icode_user_dir, hint="profile"),
    }
)
