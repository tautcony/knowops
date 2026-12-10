"""Source synchronization (Git clone/sparse-checkout/fetch/diff & local_dir/upload SHA-256 scan)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from kb_cli import __version__
from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import (
    compute_pipeline_version,
    find_doc_dir,
    find_gitignored_paths,
    is_supported_extension,
    make_doc_id,
    match_path_mapping,
    normalize_source_key,
    resolve_parser_name,
    sha256_file,
    sha256_text,
    utc_now_iso,
)
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.io_utils import atomic_write_json
from kb_cli.core.pipeline.sources import (
    ensure_source_state,
    load_registry,
    load_sync_state,
    save_sync_state,
)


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


def mark_doc_deprecated(root: Path, doc_id: str | None) -> bool:
    """Mark a committed document's governance status as ``deprecated`` if not already."""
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
        atomic_write_json(meta_path, meta)
        return True
    return False


def mark_source_file_deleted(root: Path, file_rec: dict[str, Any], *, defer_doc_writes: bool) -> int:
    """Mark a SourceFileRecord and its produced units as deleted, optionally deprecating docs immediately."""
    now = utc_now_iso()
    file_rec["status"] = "deleted"
    file_rec["updated_at"] = now
    units = file_rec.get("units") or {}
    target_doc_ids: list[str] = []
    if units:
        for urec in units.values():
            if urec.get("status") != "deleted":
                urec["status"] = "deleted"
                urec["updated_at"] = now
                if urec.get("doc_id"):
                    target_doc_ids.append(urec["doc_id"])
    elif file_rec.get("doc_id"):
        target_doc_ids.append(file_rec["doc_id"])

    if defer_doc_writes:
        return len(target_doc_ids)
    deprecated = 0
    for did in target_doc_ids:
        if mark_doc_deprecated(root, did):
            deprecated += 1
    return deprecated


def apply_pending_deprecations(root: Path, src_state: dict[str, Any]) -> int:
    """Idempotently deprecate committed documents whose unit or file record is ``deleted``."""
    deprecated = 0
    for file_rec in (src_state.get("files") or {}).values():
        units = file_rec.get("units") or {}
        if units:
            for urec in units.values():
                if urec.get("status") == "deleted" and mark_doc_deprecated(root, urec.get("doc_id")):
                    deprecated += 1
        elif file_rec.get("status") == "deleted" and mark_doc_deprecated(root, file_rec.get("doc_id")):
            deprecated += 1
    return deprecated


def _queue_file_item(
    *,
    root: Path,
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
    taxonomy: dict[str, Any] | None = None,
    branch: str | None = None,
    repo_url: str | None = None,
) -> str:
    """Queue a matched file or record it as unsupported. Returns action: queued|skipped|unsupported."""
    ext = abs_path.suffix.lower()
    if not is_supported_extension(ext, taxonomy, mapping.get("category"), mapping.get("scenario")):
        unsupported_list.append(
            {
                "source_id": source_id,
                "rel_path": rel_path,
                "extension": ext or "(none)",
                "reason": "unsupported_format",
            }
        )
        return "unsupported"

    source_key = normalize_source_key(source_id, rel_path, source_type, normalize_patterns)
    content_hash = sha256_file(abs_path)
    cat = mapping["category"]
    scn = mapping["scenario"]
    tax = taxonomy or {}
    parser_name = resolve_parser_name(tax, cat, scn, rel_path)
    pver = compute_pipeline_version(
        root,
        category=cat,
        scenario=scn,
        parser_name=parser_name,
        taxonomy=tax,
        cli_version=__version__,
    )

    files: dict[str, Any] = src_state.setdefault("files", {})
    existing = files.get(source_key)

    # Recovery priority: never skip files or units still pending, committing, or failed
    existing_units = (existing or {}).get("units") or {}
    has_incomplete_unit = any(
        u.get("status") in ("pending", "committing", "failed")
        for u in existing_units.values()
        if isinstance(u, dict)
    )
    if existing and (existing.get("status") in ("pending", "committing", "failed") or has_incomplete_unit):
        existing.update(
            raw_path=str(abs_path),
            rel_path=rel_path,
            content_hash=content_hash,
            pipeline_version=pver,
            commit_sha=commit_sha,
            commit_time=commit_time,
            category=cat,
            scenario=scn,
            owner=mapping.get("owner"),
            standard_source=mapping.get("standard_source"),
            branch=branch,
            repo_url=repo_url,
            updated_at=utc_now_iso(),
        )
        return "queued"

    # Check if user explicitly rejected this exact content via --keep-human
    ignored_hashes: dict[str, str] = src_state.get("ignored_hashes") or {}
    if not full and ignored_hashes.get(source_key) == content_hash:
        return "skipped"

    if (
        not full
        and existing
        and existing.get("status") in ("done", "pending_merge")
        and existing.get("content_hash") == content_hash
        and existing.get("pipeline_version") == pver
        and existing.get("category") == cat
        and existing.get("scenario") == scn
    ):
        return "skipped"

    doc_id = (existing or {}).get("doc_id") or make_doc_id(source_key)
    if full:
        for urec in existing_units.values():
            if isinstance(urec, dict) and urec.get("status") != "deleted":
                urec["status"] = "pending"
    files[source_key] = {
        "source_key": source_key,
        "doc_id": doc_id,
        "raw_path": str(abs_path),
        "rel_path": rel_path,
        "category": cat,
        "scenario": scn,
        "owner": mapping.get("owner"),
        "standard_source": mapping.get("standard_source"),
        "content_hash": content_hash,
        "pipeline_version": pver,
        "commit_sha": commit_sha,
        "commit_time": commit_time,
        "branch": branch,
        "repo_url": repo_url,
        "status": "pending",
        "error": None,
        "updated_at": utc_now_iso(),
        "units": existing_units,
    }
    return "queued"


def _materialize_git_snapshot_file(
    repo_dir: Path,
    commit_sha: str,
    rel_path: str,
    snapshot_root: Path,
    *,
    git_root: Path | None = None,
    sub_prefix: str = "",
) -> Path:
    """Write a file from git object store at commit_sha into snapshot_root without touching repo_dir worktree."""
    git_obj_path = f"{sub_prefix}{rel_path}" if sub_prefix else rel_path
    proc = subprocess.run(
        ["git", "show", f"{commit_sha}:{git_obj_path}"],
        cwd=str(git_root or repo_dir),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise KBError(
            code="GIT_COMMAND_FAILED",
            message=f"git show {commit_sha}:{rel_path} failed: {proc.stderr.decode('utf-8', errors='replace').strip()}",
            exit_code=EXIT_ERROR,
        )
    dst = snapshot_root / rel_path
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(proc.stdout)
    return dst


def _find_doc_id_by_source_key(root: Path, source_key: str) -> str | None:
    from kb_cli.core.paths import docs_dir

    docs_root = docs_dir(root)
    if not docs_root.is_dir():
        return None
    for meta_path in docs_root.glob("*/*/*/doc.meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (meta.get("source") or {}).get("source_key") == source_key:
            return meta.get("doc_id")
    return None


def _update_renamed_doc_meta(
    root: Path,
    doc_id: str,
    *,
    new_source_key: str,
    new_rel_path: str,
    new_raw_path: str,
    commit_sha: str,
    commit_time: str | None,
) -> bool:
    """Update source.git.file_path and source.source_key in existing doc.meta.json, preserving doc_id & curated."""
    ddir = find_doc_dir(root, doc_id)
    if not ddir:
        return False
    meta_path = ddir / "doc.meta.json"
    if not meta_path.is_file():
        return False
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    src = meta.setdefault("source", {})
    src["source_key"] = new_source_key
    src["raw_path"] = new_raw_path
    if isinstance(src.get("git"), dict):
        src["git"]["file_path"] = new_rel_path
        src["git"]["commit_sha"] = commit_sha
        if commit_time:
            src["git"]["commit_time"] = commit_time
    atomic_write_json(meta_path, meta)
    return True


def _matches_sparse_paths(rel_path: str, sparse_paths: list[str]) -> bool:
    if not sparse_paths:
        return True
    norm = rel_path.strip("/")
    for sp in sparse_paths:
        prefix = str(sp).strip("/")
        if not prefix or norm == prefix or norm.startswith(prefix + "/"):
            return True
    return False


class GitSourceSyncer:
    """Synchronizer for ``git`` sources (remote clone/fetch or local git repository)."""

    def sync(
        self,
        root: Path,
        src_cfg: dict[str, Any],
        src_state: dict[str, Any],
        *,
        normalize_patterns: list[str],
        ref: str | None,
        full: bool,
        defer_doc_writes: bool,
    ) -> dict[str, Any]:
        source_id = src_cfg["source_id"]
        local_repo_path = str(src_cfg.get("path") or "").strip()
        url = str(src_cfg.get("url") or "").strip()
        branch = str(src_cfg.get("branch") or "").strip()
        sparse_paths = src_cfg.get("sparse_paths") or []
        path_mappings = src_cfg.get("path_mappings") or []
        exclude = src_cfg.get("exclude") or []
        respect_gitignore = bool(src_cfg.get("respect_gitignore", True))
        taxonomy = load_taxonomy(root)

        warnings: list[str] = []
        local_head_branch = ""
        if local_repo_path:
            repo_dir = Path(os.path.expanduser(local_repo_path))
            if not repo_dir.is_absolute():
                repo_dir = (root / repo_dir).resolve()
            if not repo_dir.is_dir():
                raise KBError(
                    code="SOURCE_NOT_FOUND",
                    message=f"Local git repository directory does not exist: {repo_dir}",
                    exit_code=EXIT_ERROR,
                )
            check_git = subprocess.run(
                ["git", "rev-parse", "--git-dir"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
            )
            if check_git.returncode != 0:
                raise KBError(
                    code="INVALID_GIT_REPO",
                    message=f"Directory is not a valid git repository: {repo_dir}",
                    exit_code=EXIT_ERROR,
                )
            local_head_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir)
            target_ref = ref or branch or "HEAD"
        else:
            if not url:
                raise KBError(
                    code="MISSING_ARGUMENT",
                    message=f"Git source '{source_id}' requires 'url' or 'path'.",
                    exit_code=EXIT_ERROR,
                )
            from kb_cli.core.paths import git_sources_dir

            branch = branch or "main"
            repo_dir = git_sources_dir(root) / source_id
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
                _run_git(["fetch", "--all", "--tags", "--prune"], cwd=repo_dir)
                if not ref:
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
        git_root = Path(_run_git(["rev-parse", "--show-toplevel"], cwd=repo_dir))
        sub_prefix = _run_git(["rev-parse", "--show-prefix"], cwd=repo_dir)
        if sub_prefix and not sub_prefix.endswith("/"):
            sub_prefix += "/"

        if not ref:
            src_state["fetched_commit_sha"] = head_sha

        mapping_sig = sha256_text(
            json.dumps(
                {
                    "path_mappings": path_mappings,
                    "exclude": exclude,
                    "respect_gitignore": respect_gitignore,
                    "code_scenarios": (taxonomy.get("categories") or {}).get("code", {}).get("scenarios") or {},
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )
        branch_switched = False
        if local_repo_path and not ref:
            if branch:
                if local_head_branch and local_head_branch != "HEAD" and local_head_branch != branch:
                    warnings.append(
                        f"Local git repo '{repo_dir}' is on branch '{local_head_branch}', while source '{source_id}' "
                        f"targets '{branch}'; reading committed snapshot of '{branch}' ({head_sha[:10]}) without modifying worktree."
                    )
            elif local_head_branch and local_head_branch != "HEAD":
                prev_branch = src_state.get("active_branch")
                if prev_branch and prev_branch != local_head_branch:
                    branch_switched = True
                    warnings.append(
                        f"Local git repo '{repo_dir}' switched branch from '{prev_branch}' to '{local_head_branch}'; "
                        "performing full resync against the new branch."
                    )
                src_state["active_branch"] = local_head_branch

        mapping_changed = not ref and src_state.get("mapping_signature") != mapping_sig
        prev_sha = None if (full or ref or mapping_changed or branch_switched) else src_state.get("processed_commit_sha")

        def _strip_prefix(p: str) -> str:
            return p[len(sub_prefix):] if (sub_prefix and p.startswith(sub_prefix)) else p

        changed_files: list[tuple[str, str]] = []
        renamed_files: list[tuple[str, str]] = []
        deleted_files: list[str] = []

        if prev_sha and prev_sha != head_sha:
            diff_out = _run_git(["diff", "-M", "--name-status", f"{prev_sha}..{head_sha}", "--", "."], cwd=repo_dir)
            for line in diff_out.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t")
                status_code = parts[0]
                if status_code.startswith("R") and len(parts) >= 3:
                    old_p, new_p = _strip_prefix(parts[1]), _strip_prefix(parts[2])
                    if _matches_sparse_paths(new_p, sparse_paths):
                        renamed_files.append((old_p, new_p))
                    elif _matches_sparse_paths(old_p, sparse_paths):
                        deleted_files.append(old_p)
                elif status_code in ("A", "M") and len(parts) >= 2:
                    rel_p = _strip_prefix(parts[1])
                    if _matches_sparse_paths(rel_p, sparse_paths):
                        changed_files.append((status_code, rel_p))
                elif status_code == "D" and len(parts) >= 2:
                    rel_p = _strip_prefix(parts[1])
                    if _matches_sparse_paths(rel_p, sparse_paths):
                        deleted_files.append(rel_p)
        elif not prev_sha:
            ls_out = _run_git(["ls-tree", "-r", "--name-only", head_sha], cwd=repo_dir)
            ls_paths = [
                rel.strip()
                for rel in ls_out.splitlines()
                if rel.strip() and _matches_sparse_paths(rel.strip(), sparse_paths)
            ]
            ignored_set = find_gitignored_paths(repo_dir, ls_paths) if respect_gitignore else set()
            seen_skeys: set[str] = set()
            for rel_s in ls_paths:
                if rel_s in ignored_set:
                    continue
                changed_files.append(("A", rel_s))
                if match_path_mapping(rel_s, path_mappings, taxonomy=taxonomy, exclude=exclude) is not None:
                    seen_skeys.add(normalize_source_key(source_id, rel_s, "git", normalize_patterns))
            if (full or mapping_changed or branch_switched) and not ref:
                for skey, existing_file in (src_state.get("files") or {}).items():
                    if existing_file.get("status") != "deleted" and skey not in seen_skeys:
                        rel_p = existing_file.get("rel_path")
                        if rel_p:
                            deleted_files.append(rel_p)
        elif prev_sha == head_sha:
            for existing_file in (src_state.get("files") or {}).values():
                if existing_file.get("status") != "deleted" and existing_file.get("rel_path"):
                    changed_files.append(("M", existing_file["rel_path"]))

        queued = 0
        skipped = 0
        deprecated = 0
        renamed_count = 0
        unsupported_list: list[dict[str, Any]] = []
        from kb_cli.core.paths import staging_dir as kb_staging_dir

        snapshot_root = (
            (kb_staging_dir(root) / "_snapshots" / source_id / head_sha)
            if (ref or (local_repo_path and branch))
            else None
        )

        target_state = (
            src_state.setdefault("ref_snapshots", {}).setdefault(ref, {"files": {}})
            if ref
            else src_state
        )
        files_map = target_state.setdefault("files", {})

        for old_rel, new_rel in renamed_files:
            old_skey = normalize_source_key(source_id, old_rel, "git", normalize_patterns)
            new_skey = normalize_source_key(source_id, new_rel, "git", normalize_patterns)
            old_file = files_map.get(old_skey)
            preserved_doc_id = (old_file or {}).get("doc_id") or _find_doc_id_by_source_key(root, old_skey)

            abs_path = (
                _materialize_git_snapshot_file(
                    repo_dir,
                    head_sha,
                    new_rel,
                    snapshot_root,
                    git_root=git_root,
                    sub_prefix=sub_prefix,
                )
                if snapshot_root is not None
                else (repo_dir / new_rel)
            )
            if not abs_path.is_file():
                continue
            mapping = match_path_mapping(new_rel, path_mappings, taxonomy=taxonomy, exclude=exclude)
            if not mapping:
                if preserved_doc_id:
                    frec = files_map.setdefault(old_skey, {"doc_id": preserved_doc_id, "rel_path": old_rel, "units": {}})
                    if frec.get("status") != "deleted":
                        deprecated += mark_source_file_deleted(root, frec, defer_doc_writes=defer_doc_writes)
                continue

            if preserved_doc_id:
                if not defer_doc_writes:
                    _update_renamed_doc_meta(
                        root,
                        preserved_doc_id,
                        new_source_key=new_skey,
                        new_rel_path=new_rel,
                        new_raw_path=str(abs_path),
                        commit_sha=head_sha,
                        commit_time=commit_time,
                    )
                files_map.setdefault(
                    new_skey,
                    {
                        **(old_file or {}),
                        "source_key": new_skey,
                        "doc_id": preserved_doc_id,
                        "rel_path": new_rel,
                        "raw_path": str(abs_path),
                        "status": "pending",
                    },
                )
                files_map.pop(old_skey, None)
                renamed_count += 1

            action = _queue_file_item(
                root=root,
                src_state=target_state,
                source_id=source_id,
                source_type="git",
                rel_path=new_rel,
                abs_path=abs_path,
                mapping=mapping,
                normalize_patterns=normalize_patterns,
                commit_sha=head_sha,
                commit_time=commit_time,
                full=full,
                unsupported_list=unsupported_list,
                taxonomy=taxonomy,
                branch=branch or local_head_branch or "main",
                repo_url=str(repo_dir) if local_repo_path else url,
            )
            if action == "queued":
                queued += 1
            elif action == "skipped":
                skipped += 1

        diff_ignored = (
            find_gitignored_paths(repo_dir, [p for _, p in changed_files])
            if (respect_gitignore and prev_sha and prev_sha != head_sha and changed_files)
            else set()
        )
        for _status_code, rel_path in changed_files:
            if rel_path in diff_ignored:
                continue
            mapping = match_path_mapping(rel_path, path_mappings, taxonomy=taxonomy, exclude=exclude)
            if not mapping:
                continue
            if snapshot_root is not None:
                abs_path = _materialize_git_snapshot_file(
                    repo_dir,
                    head_sha,
                    rel_path,
                    snapshot_root,
                    git_root=git_root,
                    sub_prefix=sub_prefix,
                )
            else:
                abs_path = repo_dir / rel_path
                if not abs_path.is_file():
                    continue
            action = _queue_file_item(
                root=root,
                src_state=target_state,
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
                taxonomy=taxonomy,
                branch=branch or local_head_branch or "main",
                repo_url=str(repo_dir) if local_repo_path else url,
            )
            if action == "queued":
                queued += 1
            elif action == "skipped":
                skipped += 1

        for del_rel in deleted_files:
            skey = normalize_source_key(source_id, del_rel, "git", normalize_patterns)
            frec = files_map.get(skey)
            if frec and frec.get("status") != "deleted":
                deprecated += mark_source_file_deleted(root, frec, defer_doc_writes=defer_doc_writes)

        if not ref:
            src_state["mapping_signature"] = mapping_sig
        src_state["unsupported_files"] = unsupported_list
        src_state["unsupported_count"] = len(unsupported_list)
        src_state["last_sync_at"] = utc_now_iso()
        src_state["last_error"] = None

        return {
            "source_id": source_id,
            "source_type": "git",
            "ref": ref,
            "snapshot_sha": head_sha if ref else None,
            "full": full,
            "fetched_commit_sha": src_state.get("fetched_commit_sha"),
            "processed_commit_sha": src_state.get("processed_commit_sha"),
            "queued": queued,
            "skipped": skipped,
            "renamed": renamed_count,
            "deprecated": deprecated,
            "unsupported": unsupported_list,
            "warnings": warnings,
        }


class LocalDirSourceSyncer:
    """Synchronizer for ``local_dir`` and ``upload`` directory sources."""

    def sync(
        self,
        root: Path,
        src_cfg: dict[str, Any],
        src_state: dict[str, Any],
        *,
        normalize_patterns: list[str],
        conflict_policy: str,
        full: bool,
        defer_doc_writes: bool,
    ) -> dict[str, Any]:
        source_id = src_cfg["source_id"]
        source_type = str(src_cfg.get("source_type") or "local_dir")
        raw_dir = Path(src_cfg["path"])
        base_dir = raw_dir if raw_dir.is_absolute() else (root / raw_dir)
        if not base_dir.is_dir():
            err_msg = f"Local directory '{base_dir}' does not exist."
            src_state["last_error"] = err_msg
            raise KBError(code="LOCAL_DIR_NOT_FOUND", message=err_msg, exit_code=EXIT_ERROR)

        path_mappings = src_cfg.get("path_mappings") or []
        exclude = src_cfg.get("exclude") or []
        respect_gitignore = bool(src_cfg.get("respect_gitignore", True))
        taxonomy = load_taxonomy(root)
        queued = 0
        skipped = 0
        deprecated = 0
        unsupported_list: list[dict[str, Any]] = []
        warnings: list[str] = []
        seen_keys: set[str] = set()

        candidate_files: list[tuple[Path, str]] = []
        for file_path in sorted(base_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel_path = file_path.relative_to(base_dir).as_posix()
            if rel_path == ".git" or rel_path.startswith(".git/"):
                continue
            candidate_files.append((file_path, rel_path))

        from kb_cli.core.paths import sources_dir as kb_sources_dir

        inside_kb_sources = base_dir.resolve().is_relative_to(kb_sources_dir(root).resolve())
        ignored_rels = (
            find_gitignored_paths(base_dir, [rel for _, rel in candidate_files])
            if (respect_gitignore and candidate_files and not inside_kb_sources)
            else set()
        )

        grouped: dict[str, list[tuple[Path, str, dict[str, Any]]]] = {}
        for file_path, rel_path in candidate_files:
            if rel_path in ignored_rels:
                continue
            mapping = match_path_mapping(rel_path, path_mappings, taxonomy=taxonomy, exclude=exclude)
            if not mapping:
                continue
            skey = normalize_source_key(source_id, rel_path, source_type, normalize_patterns)
            grouped.setdefault(skey, []).append((file_path, rel_path, mapping))

        selected_entries: list[tuple[str, Path, str, dict[str, Any]]] = []
        for skey, entries in grouped.items():
            if len(entries) > 1:
                colliding_rels = [e[1] for e in entries]
                if conflict_policy == "latest_mtime":
                    chosen = max(entries, key=lambda e: (e[0].stat().st_mtime, e[1]))
                    warnings.append(
                        f"Source key conflict for '{skey}' in '{source_id}': selected '{chosen[1]}' "
                        f"by latest_mtime over {colliding_rels}"
                    )
                    selected_entries.append((skey, chosen[0], chosen[1], chosen[2]))
                else:
                    raise KBError(
                        code="SOURCE_KEY_CONFLICT",
                        message=(
                            f"Source key conflict for '{skey}' in source '{source_id}': {colliding_rels}. "
                            "Clean up duplicate versioned files manually or bind explicitly with 'kb-cli update <doc_id> --file <new_file>'."
                        ),
                        exit_code=EXIT_ERROR,
                        details={
                            "source_id": source_id,
                            "source_key": skey,
                            "files": colliding_rels,
                        },
                    )
            else:
                file_path, rel_path, mapping = entries[0]
                selected_entries.append((skey, file_path, rel_path, mapping))

        for skey, file_path, rel_path, mapping in selected_entries:
            seen_keys.add(skey)
            action = _queue_file_item(
                root=root,
                src_state=src_state,
                source_id=source_id,
                source_type=source_type,
                rel_path=rel_path,
                abs_path=file_path,
                mapping=mapping,
                normalize_patterns=normalize_patterns,
                commit_sha=None,
                commit_time=None,
                full=full,
                unsupported_list=unsupported_list,
                taxonomy=taxonomy,
            )
            if action == "queued":
                queued += 1
            elif action == "skipped":
                skipped += 1

        for skey, frec in list((src_state.get("files") or {}).items()):
            if frec.get("status") != "deleted" and skey not in seen_keys:
                deprecated += mark_source_file_deleted(root, frec, defer_doc_writes=defer_doc_writes)

        src_state["unsupported_files"] = unsupported_list
        src_state["unsupported_count"] = len(unsupported_list)
        src_state["last_sync_at"] = utc_now_iso()
        src_state["last_error"] = None

        return {
            "source_id": source_id,
            "source_type": source_type,
            "queued": queued,
            "skipped": skipped,
            "deprecated": deprecated,
            "unsupported": unsupported_list,
            "warnings": warnings,
        }


def sync_sources(
    root: Path,
    *,
    source_id: str | None = None,
    ref: str | None = None,
    full: bool = False,
    defer_doc_writes: bool = False,
) -> dict[str, Any]:
    """Run sync for selected (or all) registered sources and write reports/sync-report.json."""
    registry = load_registry(root)
    taxonomy = load_taxonomy(root)
    normalize_patterns = taxonomy.get("source_key_normalize_patterns") or []
    conflict_policy = str(taxonomy.get("source_key_conflict_policy") or "error")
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

    git_syncer = GitSourceSyncer()
    local_syncer = LocalDirSourceSyncer()

    source_reports: list[dict[str, Any]] = []
    all_unsupported: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    total_queued = 0

    for src_cfg in targets:
        sid = src_cfg["source_id"]
        stype = src_cfg["source_type"]
        src_state = ensure_source_state(state, sid, stype)
        try:
            if stype == "git":
                rep = git_syncer.sync(
                    root,
                    src_cfg,
                    src_state,
                    normalize_patterns=normalize_patterns,
                    ref=ref,
                    full=full,
                    defer_doc_writes=defer_doc_writes,
                )
            else:
                if stype == "upload":
                    from kb_cli.core.paths import default_upload_rel_path

                    upload_dir = Path(src_cfg.get("path") or default_upload_rel_path(root, sid))
                    resolved_upload_dir = upload_dir if upload_dir.is_absolute() else (root / upload_dir)
                    resolved_upload_dir.mkdir(parents=True, exist_ok=True)
                    if not src_cfg.get("path"):
                        src_cfg = {**src_cfg, "path": str(upload_dir)}
                rep = local_syncer.sync(
                    root,
                    src_cfg,
                    src_state,
                    normalize_patterns=normalize_patterns,
                    conflict_policy=conflict_policy,
                    full=full,
                    defer_doc_writes=defer_doc_writes,
                )
            source_reports.append(rep)
            all_unsupported.extend(rep["unsupported"])
            all_warnings.extend(rep.get("warnings") or [])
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
        "warnings": all_warnings,
        "sources": source_reports,
    }
    atomic_write_json(root / "reports" / "sync-report.json", report)
    return report
