"""YAML Config Center service with ruamel.yaml comment preservation, cross-file validation, and optimistic locking."""

from __future__ import annotations

import difflib
import io
import os
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.doc_utils import sha256_bytes
from kb_cli.core.envelope import KBError
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.sources import FORBIDDEN_SECRET_KEYS, URL_CREDENTIAL_RE, load_registry

CONFIG_FILES = {
    "workspace": "kb-cli.yaml",
    "sources": "kb/sources/registry.yaml",
    "taxonomy": "rules/taxonomy.yaml",
}

EFFECTIVE_SCOPES = {
    "workspace": {
        "search": "Applies to the next search/browse query.",
        "extraction": "Applies to newly submitted extraction jobs; queued/running jobs keep their snapshot.",
        "web.port": "Applies on the next 'kb-cli web' startup.",
    },
    "sources": {
        "sources": "Applies on the next sync or pipeline run.",
    },
    "taxonomy": {
        "categories": "UI tree updates immediately after save; parser routing & extraction_profile bindings apply to the next ingest or extraction submit.",
    },
}


def _make_yaml() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def resolve_config_path(root: Path, config_id: str) -> Path:
    if config_id not in CONFIG_FILES:
        raise ValueError(f"Unknown config_id '{config_id}'.")
    return root / CONFIG_FILES[config_id]


def compute_config_revision(path: Path) -> str:
    if not path.is_file():
        return "missing"
    return sha256_bytes(path.read_bytes())


def _to_plain(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_plain(v) for v in obj]
    return obj


def _merge_commented_map(
    target: CommentedMap,
    patch: dict[str, Any],
    *,
    _path: tuple[str, ...] = (),
) -> CommentedMap:
    """Recursively update a ruamel.yaml CommentedMap in-place to preserve comments on untouched/existing keys."""
    for k, v in patch.items():
        next_path = (*_path, str(k))
        if isinstance(v, dict) and isinstance(target.get(k), CommentedMap):
            if next_path == ("extraction", "profiles"):
                _replace_commented_map(target[k], v)
            else:
                _merge_commented_map(target[k], v, _path=next_path)
        else:
            target[k] = v
    return target


def _replace_commented_map(target: CommentedMap, new_data: dict[str, Any]) -> CommentedMap:
    """Update target CommentedMap to match new_data keys while preserving existing comments where keys remain."""
    for existing_key in list(target.keys()):
        if existing_key not in new_data:
            del target[existing_key]
    for k, v in new_data.items():
        if isinstance(v, dict) and isinstance(target.get(k), CommentedMap):
            _replace_commented_map(target[k], v)
        else:
            target[k] = v
    return target


def _dump_yaml_str(y: YAML, doc: Any) -> str:
    buf = io.StringIO()
    y.dump(doc, buf)
    return buf.getvalue()


def _list_available_skills(root: Path) -> list[str]:
    skills_dir = root / "skills" / "extraction"
    if not skills_dir.is_dir():
        return []
    return sorted(
        d.name for d in skills_dir.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()
    )


def get_config_state(root: Path, config_id: str) -> dict[str, Any]:
    path = resolve_config_path(root, config_id)
    rel_path = CONFIG_FILES[config_id]
    rev = compute_config_revision(path)
    raw_yaml = path.read_text(encoding="utf-8") if path.is_file() else ""
    y = _make_yaml()
    parsed = y.load(raw_yaml) if raw_yaml.strip() else CommentedMap()
    data = _to_plain(parsed) if parsed is not None else {}

    # Gather cross-file options for UI dropdowns
    try:
        ws_cfg = load_config(root)
    except Exception:
        ws_cfg = {}
    try:
        tax_cfg = load_taxonomy(root)
    except Exception:
        tax_cfg = {}

    profiles = list(((ws_cfg.get("extraction") or {}).get("profiles") or {}).keys())
    doc_types: list[str] = []
    for cat_key, cat_val in (tax_cfg.get("categories") or {}).items():
        for scn_key in (cat_val.get("scenarios") or {}).keys():
            doc_types.append(f"{cat_key}/{scn_key}")

    # Compute profile -> taxonomy bindings reverse map
    profile_refs: dict[str, list[str]] = {p: [] for p in profiles}
    for cat_key, cat_val in (tax_cfg.get("categories") or {}).items():
        for scn_key, scn_val in (cat_val.get("scenarios") or {}).items():
            ep = (scn_val or {}).get("extraction_profile")
            if ep:
                profile_refs.setdefault(ep, []).append(f"{cat_key}/{scn_key}")

    from kb_cli.parsers import ensure_builtin_parsers_registered
    from kb_cli.parsers.base import list_registered_parsers

    ensure_builtin_parsers_registered()
    parsers = sorted(list_registered_parsers().keys())

    return {
        "config_id": config_id,
        "file_path": rel_path,
        "config_revision": rev,
        "data": data,
        "raw_yaml": raw_yaml,
        "effective_scope": EFFECTIVE_SCOPES.get(config_id, {}),
        "options": {
            "profiles": profiles,
            "doc_types": sorted(doc_types),
            "skills": _list_available_skills(root),
            "agents": ["acp", "pi"],
            "parsers": parsers,
            "profile_references": profile_refs,
        },
    }


def validate_config_draft(
    root: Path,
    config_id: str,
    *,
    data: dict[str, Any] | None = None,
    patch: dict[str, Any] | None = None,
    expected_config_revision: str | None = None,
) -> dict[str, Any]:
    path = resolve_config_path(root, config_id)
    current_rev = compute_config_revision(path)
    original_yaml = path.read_text(encoding="utf-8") if path.is_file() else ""
    y = _make_yaml()
    doc = y.load(original_yaml) if original_yaml.strip() else CommentedMap()
    if not isinstance(doc, CommentedMap):
        doc = CommentedMap()

    if data is not None:
        _replace_commented_map(doc, data)
    elif patch is not None:
        _merge_commented_map(doc, patch)

    proposed_plain = _to_plain(doc)
    proposed_yaml = _dump_yaml_str(y, doc)

    errors: list[dict[str, str]] = []
    warnings: list[str] = []

    if config_id == "workspace":
        port = ((proposed_plain.get("web") or {}).get("port"))
        if port is not None:
            if not isinstance(port, int) or port < 1 or port > 65535:
                errors.append({"field": "web.port", "message": "web.port must be an integer between 1 and 65535."})
        enh = proposed_plain.get("extraction") or {}
        mcj = enh.get("max_concurrent_jobs")
        if mcj is not None and (not isinstance(mcj, int) or mcj < 1):
            errors.append({"field": "extraction.max_concurrent_jobs", "message": "max_concurrent_jobs must be >= 1."})
        available_skills = set(_list_available_skills(root))
        profiles = enh.get("profiles") or {}
        for pid, pval in profiles.items():
            if not isinstance(pval, dict):
                errors.append({"field": f"extraction.profiles.{pid}", "message": "Profile must be a mapping."})
                continue
            agent_val = str(pval.get("agent") or "acp").strip().lower()
            if agent_val not in ("acp", "pi"):
                errors.append({"field": f"extraction.profiles.{pid}.agent", "message": "Agent must be 'acp' or 'pi'."})
            thinking_val = str(pval.get("thinking") or "").strip().lower()
            if thinking_val and thinking_val not in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
                errors.append({"field": f"extraction.profiles.{pid}.thinking", "message": f"Invalid thinking level '{thinking_val}'."})
            tsec = pval.get("timeout_sec")
            if tsec is not None and (not isinstance(tsec, int) or tsec < 1):
                errors.append({"field": f"extraction.profiles.{pid}.timeout_sec", "message": "timeout_sec must be >= 1."})
            ma = pval.get("max_attempts")
            if ma is not None and (not isinstance(ma, int) or ma < 1):
                errors.append({"field": f"extraction.profiles.{pid}.max_attempts", "message": "max_attempts must be >= 1."})
            mc = pval.get("max_concurrency")
            if mc is not None and (not isinstance(mc, int) or mc < 1):
                errors.append({"field": f"extraction.profiles.{pid}.max_concurrency", "message": "max_concurrency must be >= 1."})
            for sid in pval.get("skills") or []:
                if available_skills and sid not in available_skills:
                    warnings.append(f"Profile '{pid}' references skill '{sid}' not found in skills/extraction/.")
        try:
            tax_cfg = load_taxonomy(root)
        except Exception:
            tax_cfg = {}
        valid_profile_ids = set(profiles.keys())
        for ck, cv in (tax_cfg.get("categories") or {}).items():
            if not isinstance(cv, dict):
                continue
            for sk, sv in (cv.get("scenarios") or {}).items():
                if not isinstance(sv, dict):
                    continue
                ep = sv.get("extraction_profile")
                if ep and ep not in valid_profile_ids:
                    errors.append(
                        {
                            "field": "extraction.profiles",
                            "message": (
                                f"Cannot remove extraction profile '{ep}' while it is referenced by "
                                f"'{ck}/{sk}' in rules/taxonomy.yaml; unbind or reassign that doc type first."
                            ),
                        }
                    )

    elif config_id == "sources":
        # Normalize legacy 'id'/'type' keys on CommentedMap before validation & YAML serialization
        raw_sources = doc.get("sources")
        if isinstance(raw_sources, list):
            for idx, raw_src in enumerate(raw_sources):
                if not isinstance(raw_src, dict):
                    continue
                if "id" in raw_src:
                    if "source_id" in raw_src and raw_src["source_id"] != raw_src["id"]:
                        errors.append(
                            {
                                "field": f"sources[{idx}].source_id",
                                "message": "Conflicting 'id' and 'source_id' fields; use 'source_id' only.",
                            }
                        )
                    else:
                        if not raw_src.get("source_id"):
                            raw_src["source_id"] = raw_src["id"]
                        del raw_src["id"]
                if "type" in raw_src:
                    if "source_type" in raw_src and raw_src["source_type"] != raw_src["type"]:
                        errors.append(
                            {
                                "field": f"sources[{idx}].source_type",
                                "message": "Conflicting 'type' and 'source_type' fields; use 'source_type' only.",
                            }
                        )
                    else:
                        if not raw_src.get("source_type"):
                            raw_src["source_type"] = raw_src["type"]
                        del raw_src["type"]
            proposed_plain = _to_plain(doc)
            proposed_yaml = _dump_yaml_str(y, doc)

        try:
            tax_cfg = load_taxonomy(root)
        except Exception:
            tax_cfg = {}
        cats = tax_cfg.get("categories") or {}
        valid_doc_types = {
            f"{ck}/{sk}"
            for ck, cv in cats.items()
            for sk in (cv.get("scenarios") or {}).keys()
        }
        if "code" in cats:
            valid_doc_types.update({"code/auto", "code/*"})
        seen_ids: set[str] = set()
        for idx, src in enumerate(proposed_plain.get("sources") or []):
            if not isinstance(src, dict):
                errors.append({"field": f"sources[{idx}]", "message": "Source entry must be a mapping."})
                continue
            sid = src.get("source_id")
            if not sid or not isinstance(sid, str):
                errors.append({"field": f"sources[{idx}].source_id", "message": "Source 'source_id' is required."})
            elif sid in seen_ids:
                errors.append({"field": f"sources[{idx}].source_id", "message": f"Duplicate source_id '{sid}'."})
            else:
                seen_ids.add(sid)
            stype = src.get("source_type")
            if not stype or stype not in ("git", "local_dir", "upload"):
                errors.append(
                    {
                        "field": f"sources[{idx}].source_type",
                        "message": "Source 'source_type' is required and must be 'git', 'local_dir', or 'upload'.",
                    }
                )
            for k, v in src.items():
                if str(k).lower() in FORBIDDEN_SECRET_KEYS and v:
                    errors.append({"field": f"sources[{idx}].{k}", "message": f"Plaintext credential '{k}' is forbidden; use auth_env."})
            url = src.get("url")
            path = src.get("path")
            if stype == "git":
                if not (isinstance(url, str) and url.strip()) and not (isinstance(path, str) and path.strip()):
                    errors.append(
                        {
                            "field": f"sources[{idx}].url",
                            "message": "Git source requires either 'url' (remote repo) or 'path' (local git repo).",
                        }
                    )
            elif stype == "local_dir":
                if not (isinstance(path, str) and path.strip()):
                    errors.append(
                        {
                            "field": f"sources[{idx}].path",
                            "message": "local_dir source requires 'path'.",
                        }
                    )
            if isinstance(url, str) and URL_CREDENTIAL_RE.match(url):
                errors.append({"field": f"sources[{idx}].url", "message": "Git URL must not embed plaintext credentials."})
            if "respect_gitignore" in src and not isinstance(src.get("respect_gitignore"), bool):
                errors.append({"field": f"sources[{idx}].respect_gitignore", "message": "'respect_gitignore' must be a boolean."})
            if "exclude" in src:
                excl = src.get("exclude")
                if not isinstance(excl, list) or any(not isinstance(x, str) for x in excl):
                    errors.append({"field": f"sources[{idx}].exclude", "message": "'exclude' must be a list of glob strings."})
            for m_idx, pm in enumerate(src.get("path_mappings") or []):
                dt = (pm or {}).get("doc_type")
                if dt and valid_doc_types and dt not in valid_doc_types:
                    errors.append(
                        {
                            "field": f"sources[{idx}].path_mappings[{m_idx}].doc_type",
                            "message": f"Unknown doc_type '{dt}' (not in rules/taxonomy.yaml).",
                        }
                    )
                pm_excl = (pm or {}).get("exclude")
                if pm_excl is not None and (not isinstance(pm_excl, list) or any(not isinstance(x, str) for x in pm_excl)):
                    errors.append(
                        {
                            "field": f"sources[{idx}].path_mappings[{m_idx}].exclude",
                            "message": "Mapping 'exclude' must be a list of glob strings.",
                        }
                    )

    elif config_id == "taxonomy":
        try:
            ws_cfg = load_config(root)
        except Exception:
            ws_cfg = {}
        valid_profiles = set(((ws_cfg.get("extraction") or {}).get("profiles") or {}).keys())
        cats = proposed_plain.get("categories")
        if not isinstance(cats, dict):
            errors.append({"field": "categories", "message": "taxonomy.yaml must define 'categories' mapping."})
        else:
            for ck, cv in cats.items():
                if not isinstance(cv, dict):
                    errors.append({"field": f"categories.{ck}", "message": "Category must be a mapping."})
                    continue
                for sk, sv in (cv.get("scenarios") or {}).items():
                    if not isinstance(sv, dict):
                        errors.append({"field": f"categories.{ck}.scenarios.{sk}", "message": "Scenario must be a mapping."})
                        continue
                    ep = sv.get("extraction_profile")
                    if ep and ep not in valid_profiles:
                        errors.append(
                            {
                                "field": f"categories.{ck}.scenarios.{sk}.extraction_profile",
                                "message": f"Referenced extraction_profile '{ep}' does not exist in kb-cli.yaml.",
                            }
                        )

    udiff = "".join(
        difflib.unified_diff(
            original_yaml.splitlines(keepends=True),
            proposed_yaml.splitlines(keepends=True),
            fromfile=f"{CONFIG_FILES[config_id]} (disk)",
            tofile=f"{CONFIG_FILES[config_id]} (proposed)",
        )
    )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "config_id": config_id,
        "file_path": CONFIG_FILES[config_id],
        "config_revision": current_rev,
        "revision_conflict": bool(expected_config_revision and expected_config_revision != current_rev),
        "effective_scope": EFFECTIVE_SCOPES.get(config_id, {}),
        "original_yaml": original_yaml,
        "proposed_yaml": proposed_yaml,
        "diff": udiff,
    }


def save_config_patch(
    root: Path,
    config_id: str,
    *,
    expected_config_revision: str,
    data: dict[str, Any] | None = None,
    patch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    path = resolve_config_path(root, config_id)
    with workspace_lock(root, exclusive=True):
        current_rev = compute_config_revision(path)
        if expected_config_revision != current_rev:
            disk_state = get_config_state(root, config_id)
            raise KBError(
                code="CONFIG_REVISION_CONFLICT",
                message=f"Config '{CONFIG_FILES[config_id]}' changed on disk (expected {expected_config_revision[:8]}, current {current_rev[:8]}).",
                details={
                    "current_revision": current_rev,
                    "disk_data": disk_state["data"],
                    "disk_yaml": disk_state["raw_yaml"],
                },
            )

        validation = validate_config_draft(
            root,
            config_id,
            data=data,
            patch=patch,
            expected_config_revision=expected_config_revision,
        )
        if not validation["valid"]:
            raise KBError(
                code="CONFIG_VALIDATION_FAILED",
                message="Configuration validation failed.",
                details={"errors": validation["errors"], "warnings": validation["warnings"]},
            )

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(validation["proposed_yaml"], encoding="utf-8")
        os.replace(tmp, path)

        saved_state = get_config_state(root, config_id)
        return {
            "ok": True,
            "config_id": config_id,
            "file_path": saved_state["file_path"],
            "config_revision": saved_state["config_revision"],
            "data": saved_state["data"],
            "raw_yaml": saved_state["raw_yaml"],
            "effective_scope": saved_state["effective_scope"],
            "warnings": validation["warnings"],
        }
