"""Workspace configuration, initialization, and contract/template loading."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import yaml

from kb_cli.core.envelope import EXIT_ERROR, KBError

DEFAULT_KB_CLI_YAML = """version: "1.1"
search:
  default_status: "published"
  include_needs_review: true
llm:
  provider: "openai_compatible"
  base_url: "http://127.0.0.1:8000/v1"
  model: "gpt-4o-mini"
  api_key_env: "KB_LLM_API_KEY"
  timeout_sec: 60
extraction:
  max_concurrent_jobs: 1
  profiles: {}
"""

DEFAULT_REGISTRY_YAML = """version: "1.1"
sources: []
"""

DEFAULT_GITIGNORE_ENTRIES = [
    "kb/sources/git/",
    "kb/sources/files/",
    "kb/sources/archive/",
    "kb/sources/sync-state.json",
    "kb/sources/staging/",
    "kb/index/",
    "kb/docs/**/*.proposed",
    "kb/docs/**/*.proposed.json",
    "kb/docs/**/doc.meta.proposed.json",
    "reports/",
    ".kb-cli/",
    ".kb-cli.lock",
    ".env*",
]


def _resources_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "resources"


def require_workspace(root: Path) -> Path:
    """Verify root is an initialized kb-cli workspace, else raise KBError."""
    resolved = root.resolve()
    config_file = resolved / "kb-cli.yaml"
    if not resolved.exists() or not config_file.is_file():
        raise KBError(
            code="WORKSPACE_NOT_INITIALIZED",
            message=f"Workspace is not initialized at {resolved} (missing kb-cli.yaml). Run 'kb-cli init' first.",
            exit_code=EXIT_ERROR,
        )
    return resolved


def load_config(root: Path) -> dict[str, Any]:
    """Load kb-cli.yaml with defaults."""
    config_path = root / "kb-cli.yaml"
    if not config_path.is_file():
        raise KBError(
            code="WORKSPACE_NOT_INITIALIZED",
            message=f"Missing kb-cli.yaml at {root}",
            exit_code=EXIT_ERROR,
        )
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise KBError(code="INVALID_CONFIG", message="kb-cli.yaml must be a YAML mapping.")
    search_cfg = data.setdefault("search", {})
    search_cfg.setdefault("default_status", "published")
    search_cfg.setdefault("include_needs_review", True)
    web_cfg = data.setdefault("web", {})
    web_cfg.setdefault("port", 8765)
    return data


def load_taxonomy(root: Path) -> dict[str, Any]:
    """Load rules/taxonomy.yaml (falling back to bundled contract)."""
    rule_path = root / "rules" / "taxonomy.yaml"
    if not rule_path.is_file():
        rule_path = _resources_dir() / "contracts" / "taxonomy.yaml"
    return yaml.safe_load(rule_path.read_text(encoding="utf-8")) or {}


def load_meta_schema(root: Path) -> dict[str, Any]:
    """Load rules/meta.schema.json (falling back to bundled contract)."""
    schema_path = root / "rules" / "meta.schema.json"
    if not schema_path.is_file():
        schema_path = _resources_dir() / "contracts" / "meta.schema.json"
    return json.loads(schema_path.read_text(encoding="utf-8"))


def load_index_schema_sql(root: Path) -> str:
    """Load rules/index_schema.sql (falling back to bundled contract)."""
    sql_path = root / "rules" / "index_schema.sql"
    if not sql_path.is_file():
        sql_path = _resources_dir() / "contracts" / "index_schema.sql"
    return sql_path.read_text(encoding="utf-8")


def init_workspace(
    target_dir: Path,
    *,
    release_skills: bool = True,
    skills_dir: str = ".agents/skills",
) -> dict[str, Any]:
    """Initialize workspace directories, config, .gitignore, rules/, Agent query skills, and AGENTS.md idempotently."""
    from kb_cli.core.skills_release import release_agent_skills, sync_agents_md
    root = target_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    preserved: list[str] = []

    dirs = [
        "kb/sources",
        "kb/sources/git",
        "kb/sources/files",
        "kb/sources/archive",
        "kb/sources/staging",
        "kb/docs",
        "kb/index",
        "rules",
        "rules/templates",
        "reports",
    ]
    for rel in dirs:
        d = root / rel
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created.append(rel + "/")

    # kb-cli.yaml
    cfg_path = root / "kb-cli.yaml"
    if cfg_path.exists():
        preserved.append("kb-cli.yaml")
    else:
        cfg_path.write_text(DEFAULT_KB_CLI_YAML, encoding="utf-8")
        created.append("kb-cli.yaml")

    # kb/sources/registry.yaml
    reg_path = root / "kb" / "sources" / "registry.yaml"
    if reg_path.exists():
        preserved.append("kb/sources/registry.yaml")
    else:
        reg_path.write_text(DEFAULT_REGISTRY_YAML, encoding="utf-8")
        created.append("kb/sources/registry.yaml")

    # .gitignore (ensure all required entries exist without wiping user lines)
    gi_path = root / ".gitignore"
    if gi_path.exists():
        existing_lines = gi_path.read_text(encoding="utf-8").splitlines()
        existing_set = {line.strip() for line in existing_lines}
        missing = [e for e in DEFAULT_GITIGNORE_ENTRIES if e not in existing_set]
        if missing:
            new_text = "\n".join(existing_lines + missing) + "\n"
            gi_path.write_text(new_text, encoding="utf-8")
        preserved.append(".gitignore")
    else:
        gi_path.write_text("\n".join(DEFAULT_GITIGNORE_ENTRIES) + "\n", encoding="utf-8")
        created.append(".gitignore")

    # Copy contracts and templates into rules/ if missing
    res = _resources_dir()
    contracts_src = res / "contracts"
    if contracts_src.is_dir():
        for src_file in sorted(contracts_src.iterdir()):
            if src_file.is_file():
                dst = root / "rules" / src_file.name
                if not dst.exists():
                    shutil.copy2(src_file, dst)
                    created.append(f"rules/{src_file.name}")
                else:
                    preserved.append(f"rules/{src_file.name}")

    templates_src = res / "templates"
    if templates_src.is_dir():
        for src_file in sorted(templates_src.iterdir()):
            if src_file.is_file():
                dst = root / "rules" / "templates" / src_file.name
                if not dst.exists():
                    shutil.copy2(src_file, dst)
                    created.append(f"rules/templates/{src_file.name}")
                else:
                    preserved.append(f"rules/templates/{src_file.name}")

    skills_result: dict[str, Any] | None = None
    agents_md_status: str | None = None
    if release_skills:
        skills_result = release_agent_skills(root, skills_dir=skills_dir, overwrite=False)
        created.extend(skills_result["released"])
        preserved.extend(skills_result["preserved"])
        agents_md_status = sync_agents_md(root, skills_dir=skills_dir)
        if agents_md_status == "created":
            created.append("AGENTS.md")
        else:
            preserved.append("AGENTS.md")

    return {
        "root": str(root),
        "created": created,
        "preserved": preserved,
        "skills": skills_result,
        "agents_md": agents_md_status,
    }
