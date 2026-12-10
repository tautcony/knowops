"""Workspace configuration, initialization, and contract/template loading."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import yaml

from kb_cli.core.envelope import EXIT_ERROR, KBError

DEFAULT_KB_CLI_YAML = """version: "1.1"
layout: standalone
search:
  default_tag_mode: all
extraction:
  max_concurrent_jobs: 1
  profiles: {}
"""

DEFAULT_REGISTRY_YAML = """version: "1.1"
sources: []
"""

DEFAULT_GITIGNORE_ENTRIES = [
    "sources/git/",
    "sources/files/",
    "sources/archive/",
    "sources/sync-state.json",
    "sources/staging/",
    "index/",
    "docs/**/*.proposed",
    "docs/**/*.proposed.json",
    "docs/**/doc.meta.proposed.json",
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
    search_cfg.setdefault("default_tag_mode", "all")
    web_cfg = data.setdefault("web", {})
    web_cfg.setdefault("port", 8765)
    pipeline_cfg = data.setdefault("pipeline", {})
    pipeline_cfg.setdefault("chunk_size", 50)
    pipeline_cfg.setdefault("index_workers", 4)
    db_cfg = data.setdefault("database", {})
    if isinstance(db_cfg, dict):
        db_cfg.setdefault("index_url", None)
        db_cfg.setdefault("jobs_url", None)
    return data


def resolve_index_db_url(root: Path) -> str:
    """Resolve the SQLAlchemy connection URL for the index database."""
    env_url = os.environ.get("KB_CLI_INDEX_DB_URL", "").strip()
    if env_url:
        return env_url
    try:
        cfg = load_config(root)
        cfg_url = (cfg.get("database") or {}).get("index_url")
        if cfg_url and str(cfg_url).strip():
            return str(cfg_url).strip()
    except KBError:
        pass
    from kb_cli.core.paths import index_db_path

    db_path = index_db_path(root).resolve()
    from sqlalchemy.engine import URL

    return URL.create("sqlite", database=db_path.as_posix()).render_as_string(hide_password=False)


def resolve_jobs_db_url(root: Path) -> str:
    """Resolve the SQLAlchemy connection URL for the jobs database."""
    env_url = os.environ.get("KB_CLI_JOBS_DB_URL", "").strip()
    if env_url:
        return env_url
    try:
        cfg = load_config(root)
        cfg_url = (cfg.get("database") or {}).get("jobs_url")
        if cfg_url and str(cfg_url).strip():
            return str(cfg_url).strip()
    except KBError:
        pass
    db_path = (root / ".kb-cli" / "jobs.sqlite").resolve()
    from sqlalchemy.engine import URL

    return URL.create("sqlite", database=db_path.as_posix()).render_as_string(hide_password=False)


_REQUIRED_TAG_SECTIONS = ("tag_taxonomy", "tag_aliases", "tag_presets")
_YAML_CACHE_LOCK = threading.Lock()
_YAML_CACHE: dict[Path, tuple[int, int, str]] = {}


def _load_yaml_dict_cached(path: Path) -> dict[str, Any]:
    st = path.stat()
    key = (st.st_mtime_ns, st.st_size)
    with _YAML_CACHE_LOCK:
        cached = _YAML_CACHE.get(path)
        if cached is not None and cached[0] == key[0] and cached[1] == key[1]:
            return json.loads(cached[2])
    parsed = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data = parsed if isinstance(parsed, dict) else {}
    encoded = json.dumps(data, ensure_ascii=False)
    with _YAML_CACHE_LOCK:
        _YAML_CACHE[path] = (key[0], key[1], encoded)
    return json.loads(encoded)


def load_taxonomy(root: Path) -> dict[str, Any]:
    """Load rules/taxonomy.yaml directly (or bundled contract if workspace file is absent)."""
    bundled_path = _resources_dir() / "contracts" / "taxonomy.yaml"
    rule_path = root / "rules" / "taxonomy.yaml"
    if not rule_path.is_file():
        return _load_yaml_dict_cached(bundled_path)
    return _load_yaml_dict_cached(rule_path)


def validate_workspace_config(root: Path) -> list[str]:
    """Return explicit diagnostic messages for deprecated config keys or missing taxonomy sections."""
    diagnostics: list[str] = []
    config_path = root / "kb-cli.yaml"
    if config_path.is_file():
        raw_cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(raw_cfg, dict):
            search_cfg = raw_cfg.get("search") or {}
            if isinstance(search_cfg, dict):
                if "default_status" in search_cfg:
                    diagnostics.append("kb-cli.yaml: deprecated key 'search.default_status' should be removed.")
                if "include_needs_review" in search_cfg:
                    diagnostics.append("kb-cli.yaml: deprecated key 'search.include_needs_review' should be removed.")

    rule_path = root / "rules" / "taxonomy.yaml"
    if rule_path.is_file():
        tax = yaml.safe_load(rule_path.read_text(encoding="utf-8")) or {}
        if isinstance(tax, dict):
            for section in _REQUIRED_TAG_SECTIONS:
                if not isinstance(tax.get(section), dict) or not tax.get(section):
                    diagnostics.append(f"rules/taxonomy.yaml: missing required tag taxonomy section '{section}'.")
    return diagnostics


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
    release_skills: bool = False,
    skills_dir: str = ".agents/skills",
    git_init: bool = True,
) -> dict[str, Any]:
    """Initialize a standalone knowledge base workspace in a new/empty directory."""
    from kb_cli.core.skills_release import release_agent_skills, sync_agents_md

    root = target_dir.resolve()
    if root.exists():
        if not root.is_dir():
            raise KBError(
                code="INVALID_TARGET_DIR",
                message=f"Target path '{root}' exists and is not a directory.",
                exit_code=EXIT_ERROR,
            )
        if any(root.iterdir()):
            raise KBError(
                code="TARGET_DIR_NOT_EMPTY",
                message=f"Target directory '{root}' already exists and is not empty. 'kb-cli init' requires a new or empty directory.",
                exit_code=EXIT_ERROR,
            )
    root.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    preserved: list[str] = []

    dirs = [
        "sources",
        "sources/git",
        "sources/files",
        "sources/archive",
        "sources/staging",
        "docs",
        "index",
        "rules",
        "rules/templates",
        "reports",
        ".kb-cli",
    ]
    for rel in dirs:
        d = root / rel
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created.append(rel + "/")

    # kb-cli.yaml
    cfg_path = root / "kb-cli.yaml"
    cfg_path.write_text(DEFAULT_KB_CLI_YAML, encoding="utf-8")
    created.append("kb-cli.yaml")

    # sources/registry.yaml
    reg_path = root / "sources" / "registry.yaml"
    reg_path.write_text(DEFAULT_REGISTRY_YAML, encoding="utf-8")
    created.append("sources/registry.yaml")

    # .gitignore
    gi_path = root / ".gitignore"
    gi_path.write_text("\n".join(DEFAULT_GITIGNORE_ENTRIES) + "\n", encoding="utf-8")
    created.append(".gitignore")

    git_initialized = False
    if git_init and shutil.which("git") and not (root / ".git").exists():
        proc = subprocess.run(["git", "init", "-b", "main"], cwd=str(root), capture_output=True, check=False)
        if proc.returncode != 0:
            proc = subprocess.run(["git", "init"], cwd=str(root), capture_output=True, check=False)
        if proc.returncode == 0:
            git_initialized = True
            created.append(".git/")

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
        "layout": "standalone",
        "git_initialized": git_initialized,
        "created": created,
        "preserved": preserved,
        "skills": skills_result,
        "agents_md": agents_md_status,
    }
