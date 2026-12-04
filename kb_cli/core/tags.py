"""Namespaced tag normalization, alias resolution, presets, and deterministic rule tagging.

All tags follow ``<namespace>:<value>``. Controlled namespaces (``role``, ``stage``,
``ops``, ``req``) are enumerated in ``taxonomy.yaml``; ``domain``/``tech`` are
semi-controlled; ``topic`` is open. Unprefixed tags that do not match an alias are
coerced to ``topic:<slug>``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Iterator

TAG_RE = re.compile(r"^[a-z][a-z0-9_]*:[a-z0-9][a-z0-9_-]*$")
_NS_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

CONTROLLED_NAMESPACES = ("role", "stage", "ops", "req")
SEMI_CONTROLLED_NAMESPACES = ("domain", "tech")
OPEN_NAMESPACE = "topic"
ALL_NAMESPACES = CONTROLLED_NAMESPACES + SEMI_CONTROLLED_NAMESPACES + (OPEN_NAMESPACE,)

# Highest origin wins when the same tag arrives from several producers.
ORIGIN_PRECEDENCE: dict[str, int] = {"rule": 1, "ast": 2, "llm": 3, "curated": 4}

# Canonical display order for role-based perspective presets: 需求分析 → 编码 → 测试 → 运维.
# Custom presets declared in taxonomy.yaml / kb-cli.yaml are appended after these.
CANONICAL_PRESET_ORDER: tuple[str, ...] = ("req", "dev", "test", "ops")

# Deterministic content rules. Each entry maps a controlled tag to case-insensitive
# regexes matched against title/summary/entities and the head of the document body.
DEFAULT_CONTENT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ops:deploy", (r"\bkubectl\b", r"\bhelm\b", r"\bdocker[- ]compose\b", r"\bsystemctl\b", r"部署", r"上线发布", r"\bdeploy(ment|ing)?\b")),
    ("ops:config", (r"环境变量", r"\bconfig(uration)?\b", r"\.properties\b", r"配置项", r"\benv\b")),
    ("ops:monitor", (r"监控", r"告警", r"\bprometheus\b", r"\bgrafana\b", r"\balert(ing)?\b")),
    ("ops:incident", (r"故障", r"排障", r"\btimeout\b", r"超时", r"ORA-\d{5}", r"\bstack ?trace\b")),
    ("ops:rollback", (r"回滚", r"\brollback\b")),
    ("ops:backup", (r"备份", r"\bbackup\b", r"恢复", r"\brestore\b")),
    ("req:interface_contract", (r"接口定义", r"接口契约", r"\bendpoint\b", r"@RequestMapping", r"@RestController", r"openapi", r"swagger")),
    ("req:data_model", (r"数据字典", r"表结构", r"\bschema\b", r"\bER\s*图\b", r"字段说明")),
    ("req:acceptance", (r"验收标准", r"用户故事", r"\bacceptance\b", r"验收条件")),
    ("req:non_functional", (r"非功能", r"性能指标", r"\bSLA\b", r"可用性", r"\bthroughput\b")),
    ("stage:deprecated", (r"已废弃", r"不再维护", r"\bdeprecated\b")),
)
_MAX_RULE_TEXT = 20000


def slugify_value(value: str) -> str:
    """Normalize a free-form value into a tag value segment (lowercase, ``_`` separators)."""
    slug = re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())
    slug = re.sub(r"[^a-z0-9_\u4e00-\u9fff-]", "", slug)
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug


def tag_namespace(tag: str) -> str:
    """Return the namespace of a tag, falling back to the open ``topic`` namespace."""
    prefix, sep, _ = str(tag or "").partition(":")
    if sep and _NS_RE.match(prefix):
        return prefix
    return OPEN_NAMESPACE


def tag_value(tag: str) -> str:
    """Return the value segment of a tag."""
    _prefix, sep, value = str(tag or "").partition(":")
    return value if sep else str(tag or "")


def is_valid_tag(tag: str) -> bool:
    return bool(TAG_RE.match(str(tag or "")))


def get_tag_taxonomy(taxonomy: dict[str, Any] | None) -> dict[str, Any]:
    section = (taxonomy or {}).get("tag_taxonomy") or {}
    return section if isinstance(section, dict) else {}


def get_tag_aliases(taxonomy: dict[str, Any] | None) -> dict[str, str]:
    """Return the alias table keyed by lowercase alias."""
    raw = (taxonomy or {}).get("tag_aliases") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip().lower(): str(v).strip() for k, v in raw.items() if str(k).strip()}


def namespace_values(taxonomy: dict[str, Any] | None, namespace: str) -> set[str]:
    ns_cfg = get_tag_taxonomy(taxonomy).get(namespace) or {}
    values = ns_cfg.get("values") if isinstance(ns_cfg, dict) else None
    if isinstance(values, dict):
        return {str(k) for k in values}
    if isinstance(values, list):
        return {str(v) for v in values}
    return set()


def is_enumerated_namespace(taxonomy: dict[str, Any] | None, namespace: str) -> bool:
    return bool(namespace_values(taxonomy, namespace))


def resolve_alias(raw: str, taxonomy: dict[str, Any] | None) -> str | None:
    """Resolve an alias (case-insensitive) to a namespaced tag."""
    aliases = get_tag_aliases(taxonomy)
    if not aliases:
        return None
    candidates = [str(raw or "").strip().lower(), slugify_value(raw)]
    for cand in candidates:
        if cand and cand in aliases:
            return aliases[cand]
    return None


def normalize_tag(raw: str, taxonomy: dict[str, Any] | None, *, coerce: bool = True) -> str | None:
    """Normalize one tag: alias resolution, namespaced lowercase, or ``topic:`` coercion.

    Returns None for empty input or values that cannot form a valid tag.
    """
    text = str(raw if raw is not None else "").strip()
    if not text:
        return None

    alias = resolve_alias(text, taxonomy)
    if alias:
        return alias.lower() if is_valid_tag(alias.lower()) else alias

    ns, sep, value = text.partition(":")
    if sep:
        ns_norm = slugify_value(ns)
        value_norm = re.sub(r"\s+", "_", value.strip().lower())
        if not _NS_RE.match(ns_norm) or not _VALUE_RE.match(value_norm):
            return None
        return f"{ns_norm}:{value_norm}"

    if not coerce:
        return None
    slug = slugify_value(text)
    if not slug or not _VALUE_RE.match(slug):
        return None
    return f"{OPEN_NAMESPACE}:{slug}"


def normalize_tags(tags: Iterable[Any], taxonomy: dict[str, Any] | None, *, coerce: bool = True) -> list[str]:
    """Normalize and deduplicate (case-insensitive) a tag iterable, preserving order."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        norm = normalize_tag(str(raw), taxonomy, coerce=coerce)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def validate_tag(raw: str, taxonomy: dict[str, Any] | None) -> tuple[bool, str | None, str | None]:
    """Validate a user/LLM supplied tag.

    Returns ``(ok, normalized, reason)``. Controlled namespaces reject values that are
    not enumerated in the taxonomy; semi-controlled/open namespaces accept any value.
    """
    norm = normalize_tag(raw, taxonomy)
    if not norm:
        return False, None, "empty or malformed tag"
    if not is_valid_tag(norm):
        return False, None, "tag must match <namespace>:<value> in lowercase"
    ns = tag_namespace(norm)
    allowed = namespace_values(taxonomy, ns)
    if ns in CONTROLLED_NAMESPACES and allowed and tag_value(norm) not in allowed:
        return False, None, f"'{tag_value(norm)}' is not an allowed value for namespace '{ns}'"
    return True, norm, None


def get_presets(taxonomy: dict[str, Any] | None, config: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Return presets from ``taxonomy.yaml`` merged with optional ``kb-cli.yaml search.presets``."""
    presets: dict[str, dict[str, Any]] = {}
    raw = (taxonomy or {}).get("tag_presets") or {}
    if isinstance(raw, dict):
        for name, val in raw.items():
            if isinstance(val, dict):
                presets[str(name)] = dict(val)
    overrides = ((config or {}).get("search") or {}).get("presets") or {}
    if isinstance(overrides, dict):
        for name, val in overrides.items():
            if isinstance(val, dict):
                merged = dict(presets.get(str(name)) or {})
                merged.update(val)
                presets[str(name)] = merged
    return presets


def ordered_preset_names(presets: dict[str, Any]) -> list[str]:
    """Order preset names canonically (需求分析 → 编码 → 测试 → 运维), then custom ones as declared."""
    ordered = [name for name in CANONICAL_PRESET_ORDER if name in presets]
    ordered += [name for name in presets if name not in CANONICAL_PRESET_ORDER]
    return ordered


def expand_preset(
    name: str,
    taxonomy: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Expand a preset into normalized ``tags`` / ``exclude_tags`` lists.

    Raises ValueError for unknown presets (callers translate it into a KBError).
    """
    presets = get_presets(taxonomy, config)
    preset = presets.get(str(name or "").strip())
    if not preset:
        known = ", ".join(ordered_preset_names(presets)) or "none"
        raise ValueError(f"Unknown tag preset '{name}' (available: {known}).")
    return {
        "name": str(name),
        "label": preset.get("label") or str(name),
        "tags": normalize_tags(preset.get("tags") or [], taxonomy),
        "exclude_tags": normalize_tags(preset.get("exclude_tags") or [], taxonomy),
    }


def split_tag_csv(values: Iterable[str] | str | None, taxonomy: dict[str, Any] | None, config: dict[str, Any] | None = None) -> list[str]:
    """Normalize a list/CSV of tag inputs (or preset names when prefixed with ``preset:``)."""
    if values is None:
        return []
    if isinstance(values, str):
        raw_items = [p.strip() for p in values.split(",") if p.strip()]
    else:
        raw_items = [str(v).strip() for v in values if str(v).strip()]
    out: list[str] = []
    for item in raw_items:
        if item.startswith("preset:"):
            out.extend(expand_preset(item.split(":", 1)[1], taxonomy, config)["tags"])
            continue
        norm = normalize_tag(item, taxonomy)
        if norm:
            out.append(norm)
    return dedupe(out)


def dedupe(tags: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        key = str(tag).lower()
        if key and key not in seen:
            seen.add(key)
            out.append(str(tag))
    return out


def excluded_tag_set(meta: dict[str, Any] | None, taxonomy: dict[str, Any] | None) -> set[str]:
    curated = (meta or {}).get("curated") or {}
    raw = curated.get("excluded_tags") or []
    return {t.lower() for t in normalize_tags(raw, taxonomy)}


def effective_tags(
    meta: dict[str, Any] | None,
    taxonomy: dict[str, Any] | None,
    *,
    ast_tags: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Compute effective tags with origin precedence.

    ``effective = (tags ∪ ast ∪ llm ∪ curated.extra) - curated.excluded``, where for a
    duplicated tag the highest-precedence origin wins (curated > llm > ast > rule).
    """
    meta = meta or {}
    curated = meta.get("curated") or {}
    details = {
        str(d.get("tag", "")).lower(): d
        for d in (meta.get("llm_tag_details") or [])
        if isinstance(d, dict) and d.get("tag")
    }

    sources: list[tuple[str, Iterable[Any]]] = [
        ("rule", meta.get("tags") or []),
        ("ast", ast_tags or []),
        ("llm", meta.get("llm_tags") or []),
        ("curated", curated.get("extra_tags") or []),
    ]
    merged: dict[str, dict[str, Any]] = {}
    for origin, values in sources:
        for raw in normalize_tags([str(v) for v in values or []], taxonomy):
            key = raw.lower()
            prev = merged.get(key)
            if prev and ORIGIN_PRECEDENCE[prev["origin"]] >= ORIGIN_PRECEDENCE[origin]:
                continue
            confidence: float | None = None
            if origin == "llm":
                detail = details.get(key) or {}
                conf = detail.get("confidence")
                if isinstance(conf, (int, float)):
                    confidence = float(conf)
            elif origin == "curated":
                confidence = 1.0
            merged[key] = {
                "tag": raw,
                "namespace": tag_namespace(raw),
                "origin": origin,
                "confidence": confidence,
            }

    excluded = excluded_tag_set(meta, taxonomy)
    ordered = sorted(
        (v for k, v in merged.items() if k not in excluded),
        key=lambda v: (v["namespace"], v["tag"]),
    )
    return ordered


def derive_rule_tags(
    *,
    title: str = "",
    summary: str = "",
    text: str = "",
    entities: Iterable[str] | None = None,
    taxonomy: dict[str, Any] | None = None,
) -> list[str]:
    """Deterministically derive tags from content and entities."""
    haystack = "\n".join(
        [
            str(title or ""),
            str(summary or ""),
            "\n".join(str(e) for e in (entities or [])),
            str(text or "")[:_MAX_RULE_TEXT],
        ]
    ).lower()
    if not haystack.strip():
        return []
    hits: list[str] = []
    for tag, patterns in DEFAULT_CONTENT_RULES:
        for pattern in patterns:
            if re.search(pattern, haystack, flags=re.IGNORECASE):
                hits.append(tag)
                break
    return normalize_tags(hits, taxonomy)


def scenario_defaults(taxonomy: dict[str, Any] | None, category: str, scenario: str) -> tuple[list[str], str | None]:
    """Return ``(default_tags, default_tag_type)`` configured for a scenario."""
    cat = ((taxonomy or {}).get("categories") or {}).get(category) or {}
    scn = (cat.get("scenarios") or {}).get(scenario) or {}
    tags = normalize_tags(scn.get("default_tags") or [], taxonomy)
    tag_type = scn.get("default_tag_type")
    return tags, (str(tag_type) if tag_type else None)


def iter_known_tags(taxonomy: dict[str, Any] | None) -> Iterator[tuple[str, str, str]]:
    """Yield ``(namespace, tag, label)`` for every enumerated tag value."""
    for ns, cfg in get_tag_taxonomy(taxonomy).items():
        if not isinstance(cfg, dict):
            continue
        values = cfg.get("values")
        if isinstance(values, dict):
            for value, meta in values.items():
                label = (meta or {}).get("label") if isinstance(meta, dict) else None
                yield str(ns), f"{ns}:{value}", str(label or value)
        elif isinstance(values, list):
            for value in values:
                yield str(ns), f"{ns}:{value}", str(value)


def load_taxonomy_for(root: Path) -> dict[str, Any]:
    """Convenience helper importing lazily to avoid a config <-> tags import cycle."""
    from kb_cli.core.config import load_taxonomy

    return load_taxonomy(root)


def list_tag_catalog(root: Path) -> dict[str, Any]:
    """Return configured namespaces, enumerated values, aliases, and presets."""
    from kb_cli.core.config import load_config, load_taxonomy

    taxonomy = load_taxonomy(root)
    config = load_config(root)

    namespaces: list[dict[str, Any]] = []
    for ns, cfg in get_tag_taxonomy(taxonomy).items():
        if not isinstance(cfg, dict):
            continue
        raw_values = cfg.get("values")
        values: list[dict[str, Any]] = []
        if isinstance(raw_values, dict):
            for value, meta in raw_values.items():
                meta = meta if isinstance(meta, dict) else {}
                values.append(
                    {
                        "tag": f"{ns}:{value}",
                        "value": str(value),
                        "label": meta.get("label") or str(value),
                        "description": meta.get("description"),
                    }
                )
        elif isinstance(raw_values, list):
            for value in raw_values:
                values.append({"tag": f"{ns}:{value}", "value": str(value), "label": str(value), "description": None})
        namespaces.append(
            {
                "namespace": str(ns),
                "label": cfg.get("label"),
                "description": cfg.get("description"),
                "tier": cfg.get("tier"),
                "values": values,
            }
        )

    aliases = [{"alias": alias, "tag": tag} for alias, tag in sorted(get_tag_aliases(taxonomy).items())]
    # Canonical order first (需求分析 → 编码 → 测试 → 运维), then any workspace-defined presets in
    # declaration order, so the CLI, Web switcher and skills all present perspectives identically.
    merged_presets = get_presets(taxonomy, config)
    presets = [
        {
            "name": name,
            "label": merged_presets[name].get("label") or name,
            "description": merged_presets[name].get("description"),
            "tags": normalize_tags(merged_presets[name].get("tags") or [], taxonomy),
            "exclude_tags": normalize_tags(merged_presets[name].get("exclude_tags") or [], taxonomy),
        }
        for name in ordered_preset_names(merged_presets)
    ]
    return {"namespaces": namespaces, "aliases": aliases, "presets": presets}


def _labels_by_tag(taxonomy: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return {
        tag: {"label": label, "namespace": ns}
        for ns, tag, label in iter_known_tags(taxonomy)
    }


def tag_facets(
    root: Path,
    *,
    categories: list[str] | None = None,
    scenarios: list[str] | None = None,
    status: str | None = None,
    preset: str | None = None,
    tags: list[str] | str | None = None,
    tag_mode: str | None = None,
    include_needs_review: bool | None = None,
) -> dict[str, Any]:
    """Aggregate document and symbol tag counts grouped by namespace."""
    from kb_cli.core.config import load_taxonomy
    from kb_cli.core.db import index_db_file, open_index_db
    from kb_cli.core.envelope import KBError
    from kb_cli.core.search.query import (
        _filter_candidates,
        resolve_include_needs_review,
        resolve_tag_params,
    )

    if not index_db_file(root).is_file():
        return {"index_ready": False, "namespaces": {}, "generation_id": None}

    taxonomy = load_taxonomy(root)
    tag_params = resolve_tag_params(root, tags=tags, preset=preset, tag_mode=tag_mode)
    inc_nr = resolve_include_needs_review(root, include_needs_review)
    try:
        conn, gen_id = open_index_db(root, check_rebuild_state=True)
    except KBError:
        return {"index_ready": False, "namespaces": {}, "generation_id": None}

    try:
        rows = _filter_candidates(
            conn,
            categories=categories,
            scenarios=scenarios,
            tags=tag_params["tags"],
            tag_mode=tag_params["tag_mode"],
            exclude_tags=tag_params["exclude_tags"],
            status=status,
            include_needs_review=inc_nr,
        )
        doc_ids = [r["doc_id"] for r in rows]

        doc_counts: dict[tuple[str, str], int] = {}
        if doc_ids:
            placeholders = ",".join("?" for _ in doc_ids)
            for namespace, tag, count in conn.execute(
                f"""
                SELECT namespace, tag, COUNT(*) FROM doc_tags
                WHERE doc_id IN ({placeholders})
                GROUP BY namespace, tag
                """,
                doc_ids,
            ).fetchall():
                doc_counts[(namespace, tag)] = int(count)

        symbol_counts: dict[tuple[str, str], int] = {}
        if doc_ids:
            placeholders = ",".join("?" for _ in doc_ids)
            for namespace, tag, count in conn.execute(
                f"""
                SELECT st.namespace, st.tag, COUNT(DISTINCT st.symbol_id)
                FROM symbol_tags st
                JOIN code_symbols s ON s.symbol_id = st.symbol_id
                WHERE s.doc_id IN ({placeholders})
                GROUP BY st.namespace, st.tag
                """,
                doc_ids,
            ).fetchall():
                symbol_counts[(namespace, tag)] = int(count)

        labels = _labels_by_tag(taxonomy)
        namespaces: dict[str, list[dict[str, Any]]] = {}
        for (namespace, tag), count in sorted(doc_counts.items()):
            namespaces.setdefault(namespace, []).append(
                {
                    "tag": tag,
                    "label": (labels.get(tag) or {}).get("label") or tag_value(tag),
                    "documents": count,
                    "symbols": symbol_counts.get((namespace, tag), 0),
                }
            )

        return {
            "index_ready": True,
            "generation_id": gen_id,
            "filtered_documents": len(doc_ids),
            "tag_mode": tag_params["tag_mode"],
            "applied_tags": tag_params["tags"],
            "namespaces": namespaces,
        }
    finally:
        conn.close()


def retag_docs(root: Path, *, doc_id: str | None = None, force: bool = False) -> dict[str, Any]:
    """Re-evaluate deterministic rule tags directly on kb/docs/ (no staging required)."""
    import json

    from kb_cli.core.config import load_taxonomy
    from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
    from kb_cli.core.envelope import EXIT_ERROR, KBError
    from kb_cli.core.search.index import run_index

    taxonomy = load_taxonomy(root)
    docs_root = root / "kb" / "docs"
    if doc_id:
        ddir = find_doc_dir(root, doc_id)
        if not ddir:
            raise KBError(code="DOC_NOT_FOUND", message=f"Document '{doc_id}' not found.", exit_code=EXIT_ERROR)
        meta_paths = [ddir / "doc.meta.json"]
    else:
        meta_paths = sorted(docs_root.glob("*/*/*/doc.meta.json")) if docs_root.is_dir() else []

    retagged: list[str] = []
    skipped_locked: list[str] = []
    unchanged: list[str] = []

    for meta_path in meta_paths:
        if not meta_path.is_file():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        did = meta.get("doc_id") or meta_path.parent.name
        gov = meta.get("governance") or {}
        if gov.get("lock_human_edits") and not force:
            skipped_locked.append(did)
            continue

        md_path = meta_path.parent / "doc.md"
        md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
        default_tags, default_tag_type = scenario_defaults(
            taxonomy, str(meta.get("category") or ""), str(meta.get("scenario") or "")
        )
        rule_tags = derive_rule_tags(
            title=str(meta.get("title") or ""),
            summary=str(meta.get("summary") or ""),
            text=md_text,
            entities=meta.get("entities") or [],
            taxonomy=taxonomy,
        )
        excluded = excluded_tag_set(meta, taxonomy)
        new_tags = [
            t
            for t in normalize_tags([*default_tags, *rule_tags], taxonomy)
            if t.lower() not in excluded
        ]
        old_tags = list(meta.get("tags") or [])
        new_tag_type = meta.get("tag_type") or default_tag_type
        if old_tags == new_tags and meta.get("tag_type") == new_tag_type:
            unchanged.append(did)
            continue

        meta["tags"] = new_tags
        meta["tag_type"] = new_tag_type
        gov["revision"] = int(gov.get("revision", 1)) + 1
        gov["updated_at"] = utc_now_iso()
        meta["governance"] = gov
        tmp = meta_path.with_name(meta_path.name + ".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(meta_path)
        retagged.append(did)

    index_result: dict[str, Any] | None = None
    if retagged:
        index_result = run_index(root, rebuild=False)

    return {
        "retagged": retagged,
        "skipped_locked": skipped_locked,
        "unchanged": unchanged,
        "forced": bool(force),
        "index": index_result,
    }
