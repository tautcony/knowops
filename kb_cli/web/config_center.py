"""YAML Config Center service with ruamel.yaml comment preservation, cross-file validation, and optimistic locking."""

from __future__ import annotations

import difflib
import io
import os
import re
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from kb_cli.core.config import load_config, load_taxonomy
from kb_cli.core.doc_utils import sha256_bytes
from kb_cli.core.envelope import KBError
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.sources import FORBIDDEN_SECRET_KEYS, URL_CREDENTIAL_RE, load_registry
from kb_cli.core.tags import is_valid_tag, iter_known_tags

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
        "pipeline.chunk_size": "Applies to the next source sync / pipeline run.",
        "pipeline.index_workers": "Applies to the next index / AST rebuild run.",
    },
    "sources": {
        "sources": "Applies on the next sync or pipeline run.",
    },
    "taxonomy": {
        "categories": "UI tree updates immediately after save; parser routing & extraction_profile bindings apply to the next ingest or extraction submit.",
        "tag_taxonomy": "Applies to the next meta/retag/index run and to extraction job snapshots created afterwards.",
    },
}


def _make_yaml() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def _config_rel_path(root: Path, config_id: str) -> str:
    if config_id not in CONFIG_FILES:
        raise ValueError(f"Unknown config_id '{config_id}'.")
    if config_id == "sources":
        from kb_cli.core.paths import registry_rel_path

        return registry_rel_path(root)
    return CONFIG_FILES[config_id]


def resolve_config_path(root: Path, config_id: str) -> Path:
    return root / _config_rel_path(root, config_id)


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
            if next_path in (
                ("extraction", "profiles"),
                ("database",),
                ("tag_taxonomy",),
                ("tag_aliases",),
                ("tag_presets",),
            ):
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
    from kb_cli.core.extraction.profiles import list_extraction_skills

    return sorted(s["skill_id"] for s in list_extraction_skills(root))


_NS_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_VALUE_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_TAG_TIERS = ("controlled", "semi", "open")


def _controlled_tag_error(tag: str, proposed_plain: dict[str, Any]) -> str | None:
    """Return an error message if *tag* uses a controlled namespace with an undeclared value."""
    tag_taxonomy = proposed_plain.get("tag_taxonomy")
    if not isinstance(tag_taxonomy, dict) or ":" not in tag:
        return None
    ns, val = tag.strip().split(":", 1)
    ns_cfg = tag_taxonomy.get(ns)
    if not isinstance(ns_cfg, dict) or ns_cfg.get("tier") != "controlled":
        return None
    raw_values = ns_cfg.get("values")
    if isinstance(raw_values, dict):
        allowed = {str(k) for k in raw_values.keys()}
    elif isinstance(raw_values, list):
        allowed = {str(v) for v in raw_values}
    else:
        allowed = set()
    if val not in allowed:
        return f"Tag '{tag}' uses controlled namespace '{ns}', but '{val}' is not declared in tag_taxonomy.{ns}.values."
    return None


def _validate_tag_sections(
    proposed_plain: dict[str, Any],
) -> tuple[list[dict[str, str]], list[str]]:
    """Validate optional tag_taxonomy / tag_aliases / tag_presets sections."""
    errors: list[dict[str, str]] = []
    warnings: list[str] = []

    tag_taxonomy = proposed_plain.get("tag_taxonomy")
    if tag_taxonomy is not None:
        if not isinstance(tag_taxonomy, dict):
            errors.append({"field": "tag_taxonomy", "message": "tag_taxonomy must be a mapping."})
        else:
            for ns, ns_cfg in tag_taxonomy.items():
                field = f"tag_taxonomy.{ns}"
                if not _NS_CODE_RE.match(str(ns)):
                    errors.append({"field": field, "message": "Namespace codes must match ^[a-z][a-z0-9_]*$."})
                if not isinstance(ns_cfg, dict):
                    errors.append({"field": field, "message": "Namespace definition must be a mapping."})
                    continue
                tier = ns_cfg.get("tier")
                if tier is not None and str(tier) not in _TAG_TIERS:
                    errors.append({"field": f"{field}.tier", "message": "tier must be 'controlled', 'semi', or 'open'."})
                values = ns_cfg.get("values")
                if values is not None and not isinstance(values, (dict, list)):
                    errors.append({"field": f"{field}.values", "message": "values must be a mapping or a list."})
                    continue
                raw_values = list(values.keys()) if isinstance(values, dict) else list(values or [])
                for value in raw_values:
                    if not _VALUE_CODE_RE.match(str(value)):
                        errors.append(
                            {
                                "field": f"{field}.values.{value}",
                                "message": "Tag values must match ^[a-z0-9][a-z0-9_-]*$.",
                            }
                        )

    known = {tag for _ns, tag, _label in iter_known_tags(proposed_plain)}
    aliases = proposed_plain.get("tag_aliases")
    if aliases is not None:
        if not isinstance(aliases, dict):
            errors.append({"field": "tag_aliases", "message": "tag_aliases must be a mapping of alias -> tag."})
        else:
            for alias, target in aliases.items():
                if not str(alias).strip():
                    errors.append({"field": "tag_aliases", "message": "Alias keys must be non-empty."})
                    continue
                target_str = str(target).strip()
                if not is_valid_tag(target_str):
                    errors.append(
                        {
                            "field": f"tag_aliases.{alias}",
                            "message": f"Alias target '{target}' must match <namespace>:<value> in lowercase.",
                        }
                    )
                else:
                    ctrl_err = _controlled_tag_error(target_str, proposed_plain)
                    if ctrl_err:
                        errors.append({"field": f"tag_aliases.{alias}", "message": ctrl_err})
                    elif known and target_str not in known:
                        warnings.append(f"Alias '{alias}' points to undeclared tag '{target}'.")

    presets = proposed_plain.get("tag_presets")
    if presets is not None:
        if not isinstance(presets, dict):
            errors.append({"field": "tag_presets", "message": "tag_presets must be a mapping of preset name to preset."})
        else:
            for name, preset in presets.items():
                field = f"tag_presets.{name}"
                if not isinstance(preset, dict):
                    errors.append({"field": field, "message": "Preset must be a mapping."})
                    continue
                for key in ("tags", "exclude_tags"):
                    vals = preset.get(key)
                    if vals is None:
                        continue
                    if not isinstance(vals, list) or any(not isinstance(x, str) for x in vals):
                        errors.append({"field": f"{field}.{key}", "message": f"'{key}' must be a list of tag strings."})
                        continue
                    for tag in vals:
                        tag_str = tag.strip()
                        if not is_valid_tag(tag_str):
                            errors.append(
                                {
                                    "field": f"{field}.{key}",
                                    "message": f"Invalid tag '{tag}'; expected <namespace>:<value> in lowercase.",
                                }
                            )
                        else:
                            ctrl_err = _controlled_tag_error(tag_str, proposed_plain)
                            if ctrl_err:
                                errors.append({"field": f"{field}.{key}", "message": ctrl_err})
                            elif known and tag_str not in known:
                                warnings.append(f"Preset '{name}' references undeclared tag '{tag}'.")

    return errors, warnings


def get_config_state(root: Path, config_id: str) -> dict[str, Any]:
    path = resolve_config_path(root, config_id)
    rel_path = _config_rel_path(root, config_id)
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
            "agents": ["acp", "pi", "icode"],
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
        chunk_size = ((proposed_plain.get("pipeline") or {}).get("chunk_size"))
        if chunk_size is not None:
            if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size < 1 or chunk_size > 5000:
                errors.append({"field": "pipeline.chunk_size", "message": "pipeline.chunk_size must be an integer between 1 and 5000."})
        index_workers = ((proposed_plain.get("pipeline") or {}).get("index_workers"))
        if index_workers is not None:
            if not isinstance(index_workers, int) or isinstance(index_workers, bool) or index_workers < 1 or index_workers > 64:
                errors.append({"field": "pipeline.index_workers", "message": "pipeline.index_workers must be an integer between 1 and 64."})
        chunk_timeout = ((proposed_plain.get("pipeline") or {}).get("chunk_timeout_sec"))
        if chunk_timeout is not None:
            if isinstance(chunk_timeout, bool) or not isinstance(chunk_timeout, (int, float)) or chunk_timeout < 1:
                errors.append({"field": "pipeline.chunk_timeout_sec", "message": "pipeline.chunk_timeout_sec must be >= 1."})
        enh = proposed_plain.get("extraction") or {}
        mode = (proposed_plain.get("search") or {}).get("default_tag_mode")
        if mode is not None and str(mode).strip().lower() not in ("all", "any"):
            errors.append({"field": "search.default_tag_mode", "message": "default_tag_mode must be 'all' or 'any'."})
        presets = (proposed_plain.get("search") or {}).get("presets")
        if presets is not None:
            if not isinstance(presets, dict):
                errors.append({"field": "search.presets", "message": "search.presets must be a mapping of preset name to preset."})
            else:
                for pname, pval in presets.items():
                    if not isinstance(pval, dict):
                        errors.append({"field": f"search.presets.{pname}", "message": "Preset must be a mapping."})
                        continue
                    for key in ("tags", "exclude_tags"):
                        vals = pval.get(key)
                        if vals is None:
                            continue
                        if not isinstance(vals, list) or any(not isinstance(x, str) for x in vals):
                            errors.append({"field": f"search.presets.{pname}.{key}", "message": f"'{key}' must be a list of tag strings."})
                            continue
                        for tag in vals:
                            if not is_valid_tag(tag.strip()):
                                errors.append(
                                    {
                                        "field": f"search.presets.{pname}.{key}",
                                        "message": f"Invalid tag '{tag}'; expected <namespace>:<value> in lowercase.",
                                    }
                                )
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
            if agent_val not in ("acp", "pi", "icode"):
                errors.append({"field": f"extraction.profiles.{pid}.agent", "message": "Agent must be 'acp', 'pi' or 'icode'."})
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
                    default_tags = sv.get("default_tags")
                    if default_tags is not None:
                        if not isinstance(default_tags, list) or any(not isinstance(x, str) for x in default_tags):
                            errors.append(
                                {
                                    "field": f"categories.{ck}.scenarios.{sk}.default_tags",
                                    "message": "default_tags must be a list of tag strings.",
                                }
                            )
                        else:
                            for tag in default_tags:
                                tag_str = tag.strip()
                                if not is_valid_tag(tag_str):
                                    errors.append(
                                        {
                                            "field": f"categories.{ck}.scenarios.{sk}.default_tags",
                                            "message": f"Invalid tag '{tag}'; expected <namespace>:<value> in lowercase.",
                                        }
                                    )
                                else:
                                    ctrl_err = _controlled_tag_error(tag_str, proposed_plain)
                                    if ctrl_err:
                                        errors.append(
                                            {
                                                "field": f"categories.{ck}.scenarios.{sk}.default_tags",
                                                "message": ctrl_err,
                                            }
                                        )
            tag_errors, tag_warnings = _validate_tag_sections(proposed_plain)
            errors.extend(tag_errors)
            warnings.extend(tag_warnings)

    rel_path = _config_rel_path(root, config_id)
    udiff = "".join(
        difflib.unified_diff(
            original_yaml.splitlines(keepends=True),
            proposed_yaml.splitlines(keepends=True),
            fromfile=f"{rel_path} (disk)",
            tofile=f"{rel_path} (proposed)",
        )
    )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "config_id": config_id,
        "file_path": rel_path,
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
                message=f"Config '{_config_rel_path(root, config_id)}' changed on disk (expected {expected_config_revision[:8]}, current {current_rev[:8]}).",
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
