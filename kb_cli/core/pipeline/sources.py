"""Source registry (kb/sources/registry.yaml) and dual-watermark sync state (kb/sources/sync-state.json)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import yaml

from kb_cli.core.envelope import EXIT_ERROR, KBError

FORBIDDEN_SECRET_KEYS = {
    "password",
    "passwd",
    "token",
    "access_token",
    "secret",
    "api_key",
    "private_key",
    "ssh_key",
    "credentials",
}

URL_CREDENTIAL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/@\s]+:[^/@\s]+@")


def _check_no_plaintext_secrets(entry: dict[str, Any]) -> None:
    for k, v in entry.items():
        if str(k).lower() in FORBIDDEN_SECRET_KEYS and v:
            raise KBError(
                code="PLAINTEXT_SECRET_FORBIDDEN",
                message=f"Plaintext credential field '{k}' is forbidden in registry.yaml; use 'auth_env' instead.",
                exit_code=EXIT_ERROR,
            )
    url = entry.get("url")
    if isinstance(url, str) and URL_CREDENTIAL_RE.match(url):
        raise KBError(
            code="PLAINTEXT_SECRET_FORBIDDEN",
            message="Git URL must not contain embedded plaintext credentials (user:pass@); use 'auth_env'.",
            exit_code=EXIT_ERROR,
        )


def load_registry(root: Path) -> dict[str, Any]:
    reg_path = root / "kb" / "sources" / "registry.yaml"
    if not reg_path.is_file():
        return {"version": "1.1", "sources": []}
    data = yaml.safe_load(reg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise KBError(code="INVALID_REGISTRY", message="kb/sources/registry.yaml must be a YAML mapping.")
    sources = data.get("sources") or []
    for src in sources:
        if isinstance(src, dict):
            _check_no_plaintext_secrets(src)
    data["sources"] = sources
    return data


def save_registry(root: Path, data: dict[str, Any]) -> None:
    reg_path = root / "kb" / "sources" / "registry.yaml"
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = reg_path.with_suffix(".yaml.tmp")
    tmp_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    os.replace(tmp_path, reg_path)


def load_sync_state(root: Path) -> dict[str, Any]:
    state_path = root / "kb" / "sources" / "sync-state.json"
    if not state_path.is_file():
        return {"version": "1.1", "sources": {}}
    data = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"version": "1.1", "sources": {}}
    data.setdefault("version", "1.1")
    data.setdefault("sources", {})
    return data


def save_sync_state(root: Path, state: dict[str, Any]) -> None:
    state_path = root / "kb" / "sources" / "sync-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp_path, state_path)


def ensure_source_state(state: dict[str, Any], source_id: str, source_type: str) -> dict[str, Any]:
    sources = state.setdefault("sources", {})
    entry = sources.setdefault(
        source_id,
        {
            "source_type": source_type,
            "fetched_commit_sha": None,
            "processed_commit_sha": None,
            "last_sync_at": None,
            "last_error": None,
            "unsupported_count": 0,
            "unsupported_files": [],
            "ignored_hashes": {},
            "items": {},
        },
    )
    entry.setdefault("source_type", source_type)
    entry.setdefault("fetched_commit_sha", None)
    entry.setdefault("processed_commit_sha", None)
    entry.setdefault("last_sync_at", None)
    entry.setdefault("last_error", None)
    entry.setdefault("unsupported_count", 0)
    entry.setdefault("unsupported_files", [])
    entry.setdefault("ignored_hashes", {})
    entry.setdefault("items", {})
    return entry


def summarize_source_state(source_cfg: dict[str, Any], src_state: dict[str, Any] | None) -> dict[str, Any]:
    src_state = src_state or {}
    items = src_state.get("items") or {}
    counts = {"pending": 0, "committing": 0, "pending_merge": 0, "done": 0, "failed": 0, "deleted": 0}
    for item in items.values():
        st = item.get("status", "pending")
        if st in counts:
            counts[st] += 1
    unsupported_count = int(src_state.get("unsupported_count") or 0)
    return {
        "source_id": source_cfg["source_id"],
        "source_type": source_cfg["source_type"],
        "fetched_commit_sha": src_state.get("fetched_commit_sha"),
        "processed_commit_sha": src_state.get("processed_commit_sha"),
        "last_sync_at": src_state.get("last_sync_at"),
        "last_error": src_state.get("last_error"),
        "pending_count": counts["pending"],
        "committing_count": counts["committing"],
        "pending_merge_count": counts["pending_merge"],
        "done_count": counts["done"],
        "failed_count": counts["failed"],
        "unsupported_count": unsupported_count,
    }


def compute_degraded_sources(root: Path, source_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Return degraded_sources list for read-only responses."""
    state = load_sync_state(root)
    degraded: list[dict[str, Any]] = []
    for sid, sdata in (state.get("sources") or {}).items():
        if source_ids is not None and sid not in source_ids:
            continue
        items = sdata.get("items") or {}
        failed_count = sum(1 for it in items.values() if it.get("status") == "failed")
        unsupported_count = int(sdata.get("unsupported_count") or 0)
        last_error = sdata.get("last_error")
        if failed_count > 0 or unsupported_count > 0 or last_error:
            degraded.append(
                {
                    "source_id": sid,
                    "failed_count": failed_count,
                    "unsupported_count": unsupported_count,
                    "last_error": last_error,
                }
            )
    return degraded


def list_sources(root: Path) -> list[dict[str, Any]]:
    registry = load_registry(root)
    state = load_sync_state(root)
    state_sources = state.get("sources") or {}
    result: list[dict[str, Any]] = []
    for src in registry.get("sources") or []:
        summary = summarize_source_state(src, state_sources.get(src["source_id"]))
        if src["source_type"] == "git":
            summary["url"] = src.get("url")
            summary["path"] = src.get("path")
            summary["branch"] = src.get("branch", "main" if src.get("url") else "")
        else:
            summary["path"] = src.get("path")
        result.append(summary)
    return result


def add_source(
    root: Path,
    *,
    source_id: str,
    source_type: str,
    url: str | None = None,
    branch: str = "main",
    auth_env: str | None = None,
    sparse_paths: list[str] | None = None,
    path: str | None = None,
    category: str | None = None,
    scenario: str | None = None,
    owner: str | None = None,
    glob: str = "**/*",
) -> dict[str, Any]:
    if source_type not in ("git", "local_dir", "upload"):
        raise KBError(
            code="INVALID_SOURCE_TYPE",
            message=f"Unsupported source type '{source_type}'. Must be 'git', 'local_dir', or 'upload'.",
        )
    registry = load_registry(root)
    for existing in registry["sources"]:
        if existing.get("source_id") == source_id:
            raise KBError(
                code="SOURCE_ALREADY_EXISTS",
                message=f"Source '{source_id}' already exists in registry.yaml.",
            )

    entry: dict[str, Any] = {
        "source_id": source_id,
        "source_type": source_type,
    }
    if source_type == "git":
        if not url and not path:
            raise KBError(code="MISSING_ARGUMENT", message="--url or --path is required for git source.")
        if path:
            entry["path"] = path
        if url:
            entry["url"] = url
        if branch:
            entry["branch"] = branch
        elif url:
            entry["branch"] = "main"
        if auth_env:
            entry["auth_env"] = auth_env
        entry["sync_mode"] = "incremental"
        if sparse_paths:
            entry["sparse_paths"] = sparse_paths
    elif source_type == "upload":
        upload_path = path or f"kb/sources/files/{source_id}"
        entry["path"] = upload_path
        resolved = Path(upload_path)
        if not resolved.is_absolute():
            resolved = root / resolved
        resolved.mkdir(parents=True, exist_ok=True)
    else:
        if not path:
            raise KBError(code="MISSING_ARGUMENT", message="--path is required for local_dir source.")
        entry["path"] = path

    if category and scenario:
        mapping: dict[str, Any] = {
            "glob": glob,
            "category": category,
            "scenario": scenario,
        }
        if owner:
            mapping["owner"] = owner
        entry["path_mappings"] = [mapping]
    else:
        entry["path_mappings"] = []

    _check_no_plaintext_secrets(entry)
    registry["sources"].append(entry)
    save_registry(root, registry)
    return entry


def get_source_status(root: Path, source_id: str | None = None) -> list[dict[str, Any]]:
    registry = load_registry(root)
    state = load_sync_state(root)
    state_sources = state.get("sources") or {}
    results: list[dict[str, Any]] = []
    for src in registry.get("sources") or []:
        if source_id and src["source_id"] != source_id:
            continue
        results.append(summarize_source_state(src, state_sources.get(src["source_id"])))
    if source_id and not results:
        raise KBError(
            code="SOURCE_NOT_FOUND",
            message=f"Source '{source_id}' not found in registry.yaml.",
        )
    return results
