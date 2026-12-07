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


def normalize_llm_tags(
    meta: dict[str, Any] | None,
    taxonomy: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Normalize ``llm_tags`` (and legacy ``llm_tag_details``) into ``[{tag, confidence?, reason?}]``."""
    meta = meta or {}
    legacy_details: dict[str, dict[str, Any]] = {}
    for item in meta.get("llm_tag_details") or []:
        if not isinstance(item, dict) or not item.get("tag"):
            continue
        for norm in normalize_tags([str(item["tag"])], taxonomy):
            legacy_details[norm.lower()] = item

    merged: dict[str, dict[str, Any]] = {}
    for item in meta.get("llm_tags") or []:
        if isinstance(item, dict):
            raw_tag = str(item.get("tag") or "").strip()
            conf = item.get("confidence")
            reason = item.get("reason")
        else:
            raw_tag = str(item or "").strip()
            conf = None
            reason = None
        if not raw_tag:
            continue
        for norm in normalize_tags([raw_tag], taxonomy):
            key = norm.lower()
            fallback = legacy_details.get(key) or {}
            if conf is None:
                conf = fallback.get("confidence")
            if reason is None:
                reason = fallback.get("reason")
            entry: dict[str, Any] = {"tag": norm}
            if isinstance(conf, (int, float)) and not isinstance(conf, bool):
                entry["confidence"] = float(conf)
            if isinstance(reason, str) and reason.strip():
                entry["reason"] = reason.strip()
            prev = merged.get(key)
            if prev is None:
                merged[key] = entry
            else:
                if "confidence" in entry and (
                    "confidence" not in prev or entry["confidence"] > prev["confidence"]
                ):
                    prev["confidence"] = entry["confidence"]
                if "reason" in entry and "reason" not in prev:
                    prev["reason"] = entry["reason"]

    for key, item in legacy_details.items():
        if key in merged:
            continue
        for norm in normalize_tags([str(item["tag"])], taxonomy):
            entry = {"tag": norm}
            conf = item.get("confidence")
            reason = item.get("reason")
            if isinstance(conf, (int, float)) and not isinstance(conf, bool):
                entry["confidence"] = float(conf)
            if isinstance(reason, str) and reason.strip():
                entry["reason"] = reason.strip()
            merged[norm.lower()] = entry
    return list(merged.values())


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
    llm_entries = normalize_llm_tags(meta, taxonomy)
    details = {entry["tag"].lower(): entry for entry in llm_entries}

    sources: list[tuple[str, Iterable[Any]]] = [
        ("rule", meta.get("tags") or []),
        ("ast", ast_tags or []),
        ("llm", [entry["tag"] for entry in llm_entries]),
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


def scenario_defaults(taxonomy: dict[str, Any] | None, category: str, scenario: str) -> list[str]:
    """Return ``default_tags`` configured for a scenario."""
    cat = ((taxonomy or {}).get("categories") or {}).get(category) or {}
    scn = (cat.get("scenarios") or {}).get(scenario) or {}
    return normalize_tags(scn.get("default_tags") or [], taxonomy)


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

