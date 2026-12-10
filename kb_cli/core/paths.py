"""Centralized workspace path resolution supporting standalone and legacy nested layouts."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml

WorkspaceLayout = Literal["standalone", "nested"]


def detect_workspace_layout(root: Path) -> WorkspaceLayout:
    """Detect whether a workspace uses standalone (flat) or legacy nested (kb/) layout."""
    resolved = root.resolve()
    cfg_path = resolved / "kb-cli.yaml"
    if cfg_path.is_file():
        try:
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                layout = raw.get("layout")
                if layout in ("standalone", "nested"):
                    return layout
                storage = raw.get("storage")
                if isinstance(storage, dict) and storage.get("layout") in ("standalone", "nested"):
                    return storage["layout"]
        except Exception:
            pass

    if (resolved / "docs").is_dir() or (resolved / "sources").is_dir() or (resolved / "index").is_dir():
        if not (resolved / "kb" / "docs").is_dir() and not (resolved / "kb" / "sources").is_dir():
            return "standalone"
    if (resolved / "kb").is_dir():
        return "nested"
    return "standalone"


def data_root(root: Path) -> Path:
    """Return the root directory containing docs/, sources/, index/, and edge-reviews.json."""
    resolved = root.resolve()
    if detect_workspace_layout(resolved) == "nested":
        return resolved / "kb"
    return resolved


def docs_dir(root: Path) -> Path:
    return data_root(root) / "docs"


def doc_dir_for(root: Path, category: str, scenario: str, doc_id: str) -> Path:
    return docs_dir(root) / category / scenario / doc_id


def sources_dir(root: Path) -> Path:
    return data_root(root) / "sources"


def git_sources_dir(root: Path) -> Path:
    return sources_dir(root) / "git"


def files_sources_dir(root: Path) -> Path:
    return sources_dir(root) / "files"


def archive_dir(root: Path) -> Path:
    return sources_dir(root) / "archive"


def staging_dir(root: Path) -> Path:
    return sources_dir(root) / "staging"


def registry_path(root: Path) -> Path:
    return sources_dir(root) / "registry.yaml"


def sync_state_path(root: Path) -> Path:
    return sources_dir(root) / "sync-state.json"


def sync_jobs_path(root: Path) -> Path:
    return sources_dir(root) / "sync-jobs.json"


def index_dir(root: Path) -> Path:
    return data_root(root) / "index"


def index_db_path(root: Path) -> Path:
    return index_dir(root) / "index.sqlite"


def catalog_path(root: Path) -> Path:
    return index_dir(root) / "catalog.json"


def edge_reviews_path(root: Path) -> Path:
    return data_root(root) / "edge-reviews.json"


def runtime_dir(root: Path) -> Path:
    return root.resolve() / ".kb-cli"


def jobs_db_path(root: Path) -> Path:
    return runtime_dir(root) / "jobs.sqlite"


def default_upload_rel_path(root: Path, source_id: str) -> str:
    prefix = "kb/sources/files" if detect_workspace_layout(root) == "nested" else "sources/files"
    return f"{prefix}/{source_id}"


def default_git_rel_path(root: Path, source_id: str) -> str:
    prefix = "kb/sources/git" if detect_workspace_layout(root) == "nested" else "sources/git"
    return f"{prefix}/{source_id}"


def registry_rel_path(root: Path) -> str:
    return "kb/sources/registry.yaml" if detect_workspace_layout(root) == "nested" else "sources/registry.yaml"


def workspace_root_for_doc_dir(doc_dir: Path) -> Path | None:
    """Derive workspace root from either <root>/docs/<cat>/<scn>/<id> or <root>/kb/docs/<cat>/<scn>/<id>."""
    parents = getattr(doc_dir, "parents", None)
    if parents is None or len(parents) < 4:
        return None
    if parents[2].name == "docs":
        if parents[3].name == "kb" and len(parents) >= 5 and not (parents[3] / "kb-cli.yaml").is_file():
            return parents[4]
        return parents[3]
    if len(parents) >= 5:
        return parents[4]
    return None
