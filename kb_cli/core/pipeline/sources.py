"""Source registry (kb/sources/registry.yaml) and dual-watermark sync state (kb/sources/sync-state.json)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import yaml

from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.io_utils import atomic_write_json, atomic_write_text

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


def _normalize_path_mappings(src: dict[str, Any]) -> None:
    mappings = src.get("path_mappings")
    if not isinstance(mappings, list):
        return
    normalized: list[dict[str, Any]] = []
    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        item = dict(mapping)
        doc_type = str(item.get("doc_type") or "").strip()
        cat = item.get("category")
        scn = item.get("scenario")
        if (not cat or not scn) and "/" in doc_type:
            parts = doc_type.split("/", 1)
            cat = cat or parts[0].strip()
            scn = scn or parts[1].strip()
        if cat:
            item["category"] = cat
        if scn:
            item["scenario"] = scn
        if cat and scn and not doc_type:
            item["doc_type"] = f"{cat}/{scn}"
        normalized.append(item)
    src["path_mappings"] = normalized


def load_registry(root: Path) -> dict[str, Any]:
    from kb_cli.core.paths import registry_path, registry_rel_path

    reg_path = registry_path(root)
    if not reg_path.is_file():
        return {"version": "1.1", "sources": []}
    data = yaml.safe_load(reg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise KBError(code="INVALID_REGISTRY", message=f"{registry_rel_path(root)} must be a YAML mapping.")
    sources = data.get("sources") or []
    for src in sources:
        if isinstance(src, dict):
            _check_no_plaintext_secrets(src)
            _normalize_path_mappings(src)
    data["sources"] = sources
    return data


def save_registry(root: Path, data: dict[str, Any]) -> None:
    from kb_cli.core.paths import registry_path

    reg_path = registry_path(root)
    atomic_write_text(reg_path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


DEFAULT_UNIT_KEY = "_default"


@dataclass
class ProducedDocRecord:
    """Single produced document unit tracked under a SourceFileRecord."""

    unit_key: str
    doc_id: str
    source_key: str
    status: str = "pending"
    content_hash: str = ""
    pipeline_version: str = ""
    source_section: str | None = None
    error: str | None = None
    updated_at: str = ""

    @classmethod
    def from_dict(
        cls,
        unit_key: str,
        data: dict[str, Any],
        *,
        parent_source_key: str,
    ) -> ProducedDocRecord:
        default_skey = (
            parent_source_key if unit_key == DEFAULT_UNIT_KEY else f"{parent_source_key}::{unit_key}"
        )
        return cls(
            unit_key=unit_key,
            doc_id=str(data.get("doc_id") or ""),
            source_key=str(data.get("source_key") or default_skey),
            status=str(data.get("status") or "pending"),
            content_hash=str(data.get("content_hash") or ""),
            pipeline_version=str(data.get("pipeline_version") or ""),
            source_section=data.get("source_section"),
            error=data.get("error"),
            updated_at=str(data.get("updated_at") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit_key": self.unit_key,
            "doc_id": self.doc_id,
            "source_key": self.source_key,
            "status": self.status,
            "content_hash": self.content_hash,
            "pipeline_version": self.pipeline_version,
            "source_section": self.source_section,
            "error": self.error,
            "updated_at": self.updated_at,
        }


@dataclass
class SourceFileRecord:
    """Tracked upstream source file and its produced document units."""

    source_key: str
    doc_id: str
    raw_path: str
    rel_path: str
    category: str
    scenario: str
    owner: str | None = None
    standard_source: str | None = None
    content_hash: str = ""
    pipeline_version: str = ""
    commit_sha: str | None = None
    commit_time: str | None = None
    branch: str | None = None
    repo_url: str | None = None
    status: str = "pending"
    error: str | None = None
    updated_at: str = ""
    units: dict[str, ProducedDocRecord] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, source_key: str, data: dict[str, Any]) -> SourceFileRecord:
        raw_units = data.get("units") or {}
        units: dict[str, ProducedDocRecord] = {}
        if isinstance(raw_units, dict):
            for ukey, udata in raw_units.items():
                if isinstance(udata, dict):
                    units[str(ukey)] = ProducedDocRecord.from_dict(
                        str(ukey), udata, parent_source_key=source_key
                    )
        return cls(
            source_key=str(data.get("source_key") or source_key),
            doc_id=str(data.get("doc_id") or ""),
            raw_path=str(data.get("raw_path") or ""),
            rel_path=str(data.get("rel_path") or ""),
            category=str(data.get("category") or "other"),
            scenario=str(data.get("scenario") or "config_files"),
            owner=data.get("owner"),
            standard_source=data.get("standard_source"),
            content_hash=str(data.get("content_hash") or ""),
            pipeline_version=str(data.get("pipeline_version") or ""),
            commit_sha=data.get("commit_sha"),
            commit_time=data.get("commit_time"),
            branch=data.get("branch"),
            repo_url=data.get("repo_url"),
            status=str(data.get("status") or "pending"),
            error=data.get("error"),
            updated_at=str(data.get("updated_at") or ""),
            units=units,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_key": self.source_key,
            "doc_id": self.doc_id,
            "raw_path": self.raw_path,
            "rel_path": self.rel_path,
            "category": self.category,
            "scenario": self.scenario,
            "owner": self.owner,
            "standard_source": self.standard_source,
            "content_hash": self.content_hash,
            "pipeline_version": self.pipeline_version,
            "commit_sha": self.commit_sha,
            "commit_time": self.commit_time,
            "branch": self.branch,
            "repo_url": self.repo_url,
            "status": self.status,
            "error": self.error,
            "updated_at": self.updated_at,
            "units": {ukey: urec.to_dict() for ukey, urec in self.units.items()},
        }


def _convert_legacy_items_to_files(items: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Convert legacy flat sync-state ``items`` into nested ``files -> units`` dicts."""
    files: dict[str, SourceFileRecord] = {}
    children: list[tuple[str, dict[str, Any]]] = []
    parent_had_split_flag: set[str] = set()

    for skey, item in items.items():
        if not isinstance(item, dict):
            continue
        if item.get("parent_source_key"):
            children.append((skey, item))
            continue
        if item.get("is_split_parent"):
            parent_had_split_flag.add(skey)
        files[skey] = SourceFileRecord.from_dict(skey, item)

    for child_skey, item in children:
        parent_key = str(item["parent_source_key"])
        parent = files.get(parent_key)
        if parent is None:
            parent = SourceFileRecord(
                source_key=parent_key,
                doc_id=str(item.get("doc_id") or ""),
                raw_path=str(item.get("raw_path") or ""),
                rel_path=str(item.get("rel_path") or ""),
                category=str(item.get("category") or "other"),
                scenario=str(item.get("scenario") or "config_files"),
                owner=item.get("owner"),
                standard_source=item.get("standard_source"),
                content_hash=str(item.get("content_hash") or ""),
                pipeline_version=str(item.get("pipeline_version") or ""),
                commit_sha=item.get("commit_sha"),
                commit_time=item.get("commit_time"),
                branch=item.get("branch"),
                repo_url=item.get("repo_url"),
                status=str(item.get("status") or "done"),
                updated_at=str(item.get("updated_at") or ""),
            )
            files[parent_key] = parent
        ukey = child_skey.rsplit("::", 1)[1] if "::" in child_skey else (str(item.get("doc_id") or child_skey))
        parent.units[ukey] = ProducedDocRecord(
            unit_key=ukey,
            doc_id=str(item.get("doc_id") or ""),
            source_key=child_skey,
            status=str(item.get("status") or "pending"),
            content_hash=str(item.get("content_hash") or ""),
            pipeline_version=str(item.get("pipeline_version") or ""),
            source_section=item.get("source_section"),
            error=item.get("error"),
            updated_at=str(item.get("updated_at") or ""),
        )

    for skey, frec in files.items():
        if not frec.units and skey not in parent_had_split_flag and frec.doc_id:
            frec.units[DEFAULT_UNIT_KEY] = ProducedDocRecord(
                unit_key=DEFAULT_UNIT_KEY,
                doc_id=frec.doc_id,
                source_key=frec.source_key,
                status=frec.status,
                content_hash=frec.content_hash,
                pipeline_version=frec.pipeline_version,
                source_section=None,
                error=frec.error,
                updated_at=frec.updated_at,
            )

    return {skey: frec.to_dict() for skey, frec in files.items()}


def _normalize_source_entry_schema(entry: dict[str, Any]) -> None:
    if "files" not in entry and isinstance(entry.get("items"), dict):
        entry["files"] = _convert_legacy_items_to_files(entry["items"])
    entry.pop("items", None)
    entry.setdefault("files", {})
    for snap in (entry.get("ref_snapshots") or {}).values():
        if isinstance(snap, dict):
            if "files" not in snap and isinstance(snap.get("items"), dict):
                snap["files"] = _convert_legacy_items_to_files(snap["items"])
            snap.pop("items", None)
            snap.setdefault("files", {})


class SyncStateStore:
    """Encapsulated reader/writer for ``kb/sources/sync-state.json``."""

    def __init__(self, root: Path, data: dict[str, Any]) -> None:
        self.root = root
        self.data = data

    @classmethod
    def load(cls, root: Path) -> SyncStateStore:
        from kb_cli.core.paths import sync_state_path

        state_path = sync_state_path(root)
        if not state_path.is_file():
            return cls(root, {"version": "1.1", "sources": {}})
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return cls(root, {"version": "1.1", "sources": {}})
        raw.setdefault("version", "1.1")
        sources = raw.setdefault("sources", {})
        if isinstance(sources, dict):
            for entry in sources.values():
                if isinstance(entry, dict):
                    _normalize_source_entry_schema(entry)
        return cls(root, raw)

    def save(self) -> None:
        from kb_cli.core.paths import sync_state_path

        state_path = sync_state_path(self.root)
        atomic_write_json(state_path, self.data)

    def ensure_source(self, source_id: str, source_type: str) -> dict[str, Any]:
        return ensure_source_state(self.data, source_id, source_type)

    def iter_files(self, source_id: str | None = None) -> Iterator[tuple[str, SourceFileRecord]]:
        for sid, src_state in (self.data.get("sources") or {}).items():
            if source_id is not None and sid != source_id:
                continue
            for skey, fdata in (src_state.get("files") or {}).items():
                if isinstance(fdata, dict):
                    yield sid, SourceFileRecord.from_dict(skey, fdata)

    def set_file(self, source_id: str, record: SourceFileRecord) -> None:
        src_state = self.data["sources"][source_id]
        src_state.setdefault("files", {})[record.source_key] = record.to_dict()

    def iter_units(
        self, source_id: str | None = None
    ) -> Iterator[tuple[str, SourceFileRecord, ProducedDocRecord]]:
        for sid, frec in self.iter_files(source_id=source_id):
            for urec in frec.units.values():
                yield sid, frec, urec

    def find_by_doc_id(self, doc_id: str) -> tuple[str, SourceFileRecord, ProducedDocRecord | None] | None:
        for sid, frec in self.iter_files():
            for urec in frec.units.values():
                if urec.doc_id == doc_id:
                    return sid, frec, urec
            if frec.doc_id == doc_id and not frec.units:
                return sid, frec, None
        return None


def load_sync_state(root: Path) -> dict[str, Any]:
    return SyncStateStore.load(root).data


def save_sync_state(root: Path, state: dict[str, Any]) -> None:
    from kb_cli.core.paths import sync_state_path

    state_path = sync_state_path(root)
    atomic_write_json(state_path, state)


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
            "files": {},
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
    _normalize_source_entry_schema(entry)
    return entry


def _iter_source_doc_statuses(src_state: dict[str, Any]) -> list[str]:
    statuses: list[str] = []
    for fdata in (src_state.get("files") or {}).values():
        if not isinstance(fdata, dict):
            continue
        units = fdata.get("units") or {}
        if units:
            for udata in units.values():
                if isinstance(udata, dict):
                    statuses.append(str(udata.get("status") or "pending"))
        else:
            statuses.append(str(fdata.get("status") or "pending"))
    return statuses


def summarize_source_state(source_cfg: dict[str, Any], src_state: dict[str, Any] | None) -> dict[str, Any]:
    src_state = src_state or {}
    counts = {"pending": 0, "committing": 0, "pending_merge": 0, "done": 0, "failed": 0, "deleted": 0}
    for st in _iter_source_doc_statuses(src_state):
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
        statuses = _iter_source_doc_statuses(sdata)
        failed_count = sum(1 for st in statuses if st == "failed")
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
        from kb_cli.core.paths import default_upload_rel_path

        upload_path = path or default_upload_rel_path(root, source_id)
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
