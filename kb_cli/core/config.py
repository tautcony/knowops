"""Workspace configuration, initialization, and contract/template loading."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import yaml

from kb_cli.core.envelope import EXIT_ERROR, KBError

DEFAULT_KB_CLI_YAML = """version: "1.1"
search:
  include_needs_review: true
  default_tag_mode: all
graph:
  allow_draft_unlock: true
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
    "kb/sources/sync-jobs.json",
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
    # Older workspaces can still contain this unused key. Search status is
    # selected explicitly by the caller.
    search_cfg.pop("default_status", None)
    search_cfg.setdefault("include_needs_review", True)
    search_cfg.setdefault("default_tag_mode", "all")
    graph_cfg = data.setdefault("graph", {})
    graph_cfg.setdefault("allow_draft_unlock", True)
    web_cfg = data.setdefault("web", {})
    web_cfg.setdefault("port", 8765)
    pipeline_cfg = data.setdefault("pipeline", {})
    pipeline_cfg.setdefault("chunk_size", 50)
    return data


_TAG_SECTIONS = ("tag_taxonomy", "tag_aliases", "tag_presets")
_SCENARIO_TAG_KEYS = ("default_tags", "default_tag_type")


def _fill_missing(target: dict[str, Any], base: dict[str, Any]) -> None:
    """Recursively copy keys absent from `target` using `base` values (target wins)."""
    for key, value in base.items():
        if key not in target:
            target[key] = copy.deepcopy(value)
        elif isinstance(target[key], dict) and isinstance(value, dict):
            _fill_missing(target[key], value)


def _merge_tag_defaults(bundled: dict[str, Any], workspace: dict[str, Any]) -> dict[str, Any]:
    """Backfill tag taxonomy sections so older workspaces still understand namespaced tags."""
    for section in _TAG_SECTIONS:
        base_val = bundled.get(section)
        if not isinstance(base_val, dict) or not base_val:
            continue
        cur_val = workspace.get(section)
        if not isinstance(cur_val, dict) or not cur_val:
            workspace[section] = copy.deepcopy(base_val)
        else:
            _fill_missing(cur_val, base_val)

    bundled_cats = bundled.get("categories") or {}
    for cat, cat_val in (workspace.get("categories") or {}).items():
        if not isinstance(cat_val, dict):
            continue
        base_scns = ((bundled_cats.get(cat) or {}).get("scenarios") or {})
        for scn, scn_val in (cat_val.get("scenarios") or {}).items():
            if not isinstance(scn_val, dict):
                continue
            base_scn = base_scns.get(scn) or {}
            for key in _SCENARIO_TAG_KEYS:
                if key not in scn_val and key in base_scn:
                    scn_val[key] = copy.deepcopy(base_scn[key])
    return workspace


def load_taxonomy(root: Path) -> dict[str, Any]:
    """Load rules/taxonomy.yaml, backfilling tag taxonomy sections from the bundled contract.

    Existing workspaces keep their own categories/parsers, but gain `tag_taxonomy`,
    `tag_aliases`, `tag_presets`, and per-scenario `default_tags` / `default_tag_type`
    when those sections are missing locally.
    """
    bundled_path = _resources_dir() / "contracts" / "taxonomy.yaml"
    rule_path = root / "rules" / "taxonomy.yaml"
    if not rule_path.is_file():
        return yaml.safe_load(bundled_path.read_text(encoding="utf-8")) or {}
    workspace = yaml.safe_load(rule_path.read_text(encoding="utf-8")) or {}
    if not isinstance(workspace, dict):
        return {}
    if not bundled_path.is_file():
        return workspace
    bundled = yaml.safe_load(bundled_path.read_text(encoding="utf-8")) or {}
    return _merge_tag_defaults(bundled, workspace)


def load_meta_schema(root: Path) -> dict[str, Any]:
    """Load bundled meta.schema.json contract (always matches current kb-cli version)."""
    schema_path = _resources_dir() / "contracts" / "meta.schema.json"
    return json.loads(schema_path.read_text(encoding="utf-8"))


def load_index_schema_sql(root: Path) -> str:
    """Load bundled index_schema.sql contract (always matches current kb-cli version)."""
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
