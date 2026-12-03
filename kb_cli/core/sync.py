"""Source synchronization (Git clone/sparse-checkout/fetch/diff & local_dir SHA-256 scan)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import (
    ALLOWED_PLAIN_EXTENSIONS,
    find_doc_dir,
    make_doc_id,
    match_path_mapping,
    normalize_source_key,
    sha256_file,
    utc_now_iso,
)
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.sources import ensure_source_state, load_registry, load_sync_state, save_sync_state


def _run_git(args: list[str], cwd: Path | None = None) -> str:
    if shutil.which("git") is None:
        raise KBError(
            code="GIT_NOT_FOUND",
            message="git binary not found in PATH.",
            exit_code=EXIT_ERROR,
        )
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise KBError(
            code="GIT_COMMAND_FAILED",
            message=f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}",
            exit_code=EXIT_ERROR,
        )
    return proc.stdout.strip()


def _mark_doc_deprecated(root: Path, doc_id: str | None) -> bool:
    if not doc_id:
        return False
    ddir = find_doc_dir(root, doc_id)
    if not ddir:
        return False
    meta_path = ddir / "doc.meta.json"
    if not meta_path.is_file():
        return False
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    gov = meta.setdefault("governance", {})
    if gov.get("status") != "deprecated":
        gov["status"] = "deprecated"
        gov["revision"] = int(gov.get("revision", 1)) + 1
        tmp = meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, meta_path)
        return True
    return False


def _queue_file_item(
    *,
    src_state: dict[str, Any],
    source_id: str,
    source_type: str,
    rel_path: str,
    abs_path: Path,
    mapping: dict[str, Any],
    normalize_patterns: list[str],
    commit_sha: str | None,
    commit_time: str | None,
    full: bool,
    unsupported_list: list[dict[str, Any]],
) -> str:
    """Queue a matched file or record it as unsupported. Returns action: queued|skipped|unsupported."""
    ext = abs_path.suffix.lower()
    if ext not in ALLOWED_PLAIN_EXTENSIONS:
        unsupported_list.append(
            {
                "source_id": source_id,
                "rel_path": rel_path,
                "extension": ext or "(none)",
                "reason": "unsupported_format_in_m0",
            }
        )
        return "unsupported"

    source_key = normalize_source_key(source_id, rel_path, source_type, normalize_patterns)
    content_hash = sha256_file(abs_path)
    items: dict[str, Any] = src_state.setdefault("items", {})
    existing = items.get(source_key)

    # Recovery priority: never skip items that are still pending, committing, or failed
    if existing and existing.get("status") in ("pending", "committing", "failed"):
        existing["raw_path"] = str(abs_path)
        existing["rel_path"] = rel_path
        existing["content_hash"] = content_hash
        existing["commit_sha"] = commit_sha
        existing["commit_time"] = commit_time
        existing["updated_at"] = utc_now_iso()
        return "queued"

    # Check if user explicitly rejected this exact content via --keep-human
    ignored_hashes: dict[str, str] = src_state.get("ignored_hashes") or {}
    if not full and ignored_hashes.get(source_key) == content_hash:
        return "skipped"

    if (
        not full
        and existing
        and existing.get("status") == "done"
        and existing.get("content_hash") == content_hash
    ):
        return "skipped"

    doc_id = (existing or {}).get("doc_id") or make_doc_id(source_key)
    items[source_key] = {
        "source_key": source_key,
        "doc_id": doc_id,
        "raw_path": str(abs_path),
        "rel_path": rel_path,
        "category": mapping["category"],
        "scenario": mapping["scenario"],
        "owner": mapping.get("owner"),
        "standard_source": mapping.get("standard_source"),
        "content_hash": content_hash,
        "commit_sha": commit_sha,
        "commit_time": commit_time,
        "status": "pending",
        "error": None,
        "updated_at": utc_now_iso(),
    }
    return "queued"


def _sync_git_source(
    root: Path,
    src_cfg: dict[str, Any],
    src_state: dict[str, Any],
    normalize_patterns: list[str],
    ref: str | None,
    full: bool,
) -> dict[str, Any]:
    source_id = src_cfg["source_id"]
    repo_dir = root / "sources" / "git" / source_id
    url = src_cfg["url"]
    branch = src_cfg.get("branch", "main")
    sparse_paths = src_cfg.get("sparse_paths") or []
    path_mappings = src_cfg.get("path_mappings") or []

    if not (repo_dir / ".git").is_dir():
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        if sparse_paths:
            _run_git(["clone", "--filter=blob:none", "--no-checkout", "--branch", branch, url, str(repo_dir)])
            _run_git(["sparse-checkout", "init", "--cone"], cwd=repo_dir)
            _run_git(["sparse-checkout", "set", *sparse_paths], cwd=repo_dir)
            _run_git(["checkout", branch], cwd=repo_dir)
        else:
            _run_git(["clone", "--branch", branch, url, str(repo_dir)])
    else:
        _run_git(["fetch", "--all", "--prune"], cwd=repo_dir)
        if not ref:
            # Fast-forward local tracking branch if possible, or reset to origin/<branch>
            origin_ref = f"origin/{branch}"
            check = subprocess.run(
                ["git", "rev-parse", "--verify", origin_ref],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
            )
            if check.returncode == 0:
                _run_git(["checkout", "-B", branch, origin_ref], cwd=repo_dir)

    target_ref = ref or "HEAD"
    head_sha = _run_git(["rev-parse", target_ref], cwd=repo_dir)
    commit_time = _run_git(["show", "-s", "--format=%cI", head_sha], cwd=repo_dir)

    if not ref:
        src_state["fetched_commit_sha"] = head_sha

    prev_sha = None if (full or ref) else src_state.get("processed_commit_sha")

    changed_files: list[tuple[str, str]] = []
    deleted_files: list[str] = []

    if prev_sha and prev_sha != head_sha:
        diff_out = _run_git(["diff", "-M", "--name-status", f"{prev_sha}..{head_sha}"], cwd=repo_dir)
        for line in diff_out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            status_code = parts[0]
            if status_code.startswith("R") and len(parts) >= 3:
                deleted_files.append(parts[1])
                changed_files.append(("A", parts[2]))
            elif status_code in ("A", "M") and len(parts) >= 2:
                changed_files.append((status_code, parts[1]))
            elif status_code == "D" and len(parts) >= 2:
                deleted_files.append(parts[1])
    elif not prev_sha:
        ls_out = _run_git(["ls-tree", "-r", "--name-only", head_sha], cwd=repo_dir)
        for rel in ls_out.splitlines():
            if rel.strip():
                changed_files.append(("A", rel.strip()))

    queued = 0
    skipped = 0
    deprecated = 0
    unsupported_list: list[dict[str, Any]] = []

    for _status_code, rel_path in changed_files:
        abs_path = repo_dir / rel_path
        if not abs_path.is_file():
            continue
        mapping = match_path_mapping(rel_path, path_mappings)
        if not mapping:
            continue
        action = _queue_file_item(
            src_state=src_state,
            source_id=source_id,
            source_type="git",
            rel_path=rel_path,
            abs_path=abs_path,
            mapping=mapping,
            normalize_patterns=normalize_patterns,
            commit_sha=head_sha,
            commit_time=commit_time,
            full=full,
            unsupported_list=unsupported_list,
        )
        if action == "queued":
            queued += 1
        elif action == "skipped":
            skipped += 1

    items = src_state.get("items") or {}
    for del_rel in deleted_files:
        skey = normalize_source_key(source_id, del_rel, "git", normalize_patterns)
        item = items.get(skey)
        if item:
            item["status"] = "deleted"
            item["updated_at"] = utc_now_iso()
            if _mark_doc_deprecated(root, item.get("doc_id")):
                deprecated += 1

    src_state["unsupported_files"] = unsupported_list
    src_state["unsupported_count"] = len(unsupported_list)
    src_state["last_sync_at"] = utc_now_iso()
    src_state["last_error"] = None

    return {
        "source_id": source_id,
        "source_type": "git",
        "fetched_commit_sha": src_state.get("fetched_commit_sha"),
        "processed_commit_sha": src_state.get("processed_commit_sha"),
        "queued": queued,
        "skipped": skipped,
        "deprecated": deprecated,
        "unsupported": unsupported_list,
    }


def _sync_local_dir_source(
    root: Path,
    src_cfg: dict[str, Any],
    src_state: dict[str, Any],
    normalize_patterns: list[str],
    full: bool,
) -> dict[str, Any]:
    source_id = src_cfg["source_id"]
    raw_dir = Path(src_cfg["path"])
    base_dir = raw_dir if raw_dir.is_absolute() else (root / raw_dir)
    if not base_dir.is_dir():
        err_msg = f"Local directory '{base_dir}' does not exist."
        src_state["last_error"] = err_msg
        raise KBError(code="LOCAL_DIR_NOT_FOUND", message=err_msg, exit_code=EXIT_ERROR)

    path_mappings = src_cfg.get("path_mappings") or []
    queued = 0
    skipped = 0
    deprecated = 0
    unsupported_list: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for file_path in sorted(base_dir.rglob("*")):
        if not file_path.is_file():
            continue
        rel_path = file_path.relative_to(base_dir).as_posix()
        mapping = match_path_mapping(rel_path, path_mappings)
        if not mapping:
            continue
        skey = normalize_source_key(source_id, rel_path, "local_dir", normalize_patterns)
        seen_keys.add(skey)
        action = _queue_file_item(
            src_state=src_state,
            source_id=source_id,
            source_type="local_dir",
            rel_path=rel_path,
            abs_path=file_path,
            mapping=mapping,
            normalize_patterns=normalize_patterns,
            commit_sha=None,
            commit_time=None,
            full=full,
            unsupported_list=unsupported_list,
        )
        if action == "queued":
            queued += 1
        elif action == "skipped":
            skipped += 1

    # Detect deleted files
    for skey, item in list((src_state.get("items") or {}).items()):
        if item.get("status") != "deleted" and skey not in seen_keys:
            item["status"] = "deleted"
            item["updated_at"] = utc_now_iso()
            if _mark_doc_deprecated(root, item.get("doc_id")):
                deprecated += 1

    src_state["unsupported_files"] = unsupported_list
    src_state["unsupported_count"] = len(unsupported_list)
    src_state["last_sync_at"] = utc_now_iso()
    src_state["last_error"] = None

    return {
        "source_id": source_id,
        "source_type": "local_dir",
        "queued": queued,
        "skipped": skipped,
        "deprecated": deprecated,
        "unsupported": unsupported_list,
    }


def sync_sources(
    root: Path,
    *,
    source_id: str | None = None,
    ref: str | None = None,
    full: bool = False,
) -> dict[str, Any]:
    """Run sync for selected (or all) registered sources and write reports/sync-report.json."""
    registry = load_registry(root)
    taxonomy = load_taxonomy(root)
    normalize_patterns = taxonomy.get("source_key_normalize_patterns") or []
    state = load_sync_state(root)

    targets = [
        s for s in registry.get("sources") or []
        if source_id is None or s.get("source_id") == source_id
    ]
    if source_id and not targets:
        raise KBError(
            code="SOURCE_NOT_FOUND",
            message=f"Source '{source_id}' not found in registry.yaml.",
            exit_code=EXIT_ERROR,
        )

    source_reports: list[dict[str, Any]] = []
    all_unsupported: list[dict[str, Any]] = []
    total_queued = 0

    for src_cfg in targets:
        sid = src_cfg["source_id"]
        stype = src_cfg["source_type"]
        src_state = ensure_source_state(state, sid, stype)
        try:
            if stype == "git":
                rep = _sync_git_source(root, src_cfg, src_state, normalize_patterns, ref, full)
            else:
                rep = _sync_local_dir_source(root, src_cfg, src_state, normalize_patterns, full)
            source_reports.append(rep)
            all_unsupported.extend(rep["unsupported"])
            total_queued += rep["queued"]
        except KBError as exc:
            src_state["last_error"] = exc.message
            save_sync_state(root, state)
            raise

    save_sync_state(root, state)

    report = {
        "generated_at": utc_now_iso(),
        "total_queued": total_queued,
        "unsupported": all_unsupported,
        "sources": source_reports,
    }
    report_path = root / "reports" / "sync-report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
