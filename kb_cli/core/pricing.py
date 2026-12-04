"""Model pricing store, models.dev synchronization, and extraction job cost calculation."""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import utc_now_iso

MODELS_DEV_API_URL = "https://models.dev/api.json"

COMMON_PROVIDERS: list[str] = [
    "anthropic",
    "openai",
    "google",
    "deepseek",
    "xai",
    "mistral",
    "alibaba",
    "zhipuai",
    "moonshotai",
    "minimax",
]

# Preferred provider order when deduplicating identical model IDs across providers.
_PROVIDER_PRIORITY: dict[str, int] = {pid: idx for idx, pid in enumerate(COMMON_PROVIDERS)}

_CATALOG_CACHE: dict[str, Any] = {"fetched_at": 0.0, "data": None}
_CATALOG_TTL_SEC = 300.0


def pricing_file_path(root: Path) -> Path:
    return root / ".kb-cli" / "model_pricing.json"


def _default_pricing_state() -> dict[str, Any]:
    return {
        "sync_enabled": False,
        "sync_scope": "common",  # "common" | "all" | "custom"
        "selected_providers": list(COMMON_PROVIDERS),
        "last_synced_at": None,
        "models": {},
    }


def _normalize_model_entry(model_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or model_id).strip(),
        "name": str(raw.get("name") or model_id).strip(),
        "provider": str(raw.get("provider") or "").strip(),
        "input": float(raw.get("input") or 0.0),
        "output": float(raw.get("output") or 0.0),
        "cache_read": float(raw.get("cache_read") or 0.0),
        "cache_write": float(raw.get("cache_write") or 0.0),
        "source": str(raw.get("source") or "custom"),
        "updated_at": raw.get("updated_at") or utc_now_iso(),
    }


def load_pricing_state(root: Path) -> dict[str, Any]:
    """Load model pricing state from .kb-cli/model_pricing.json."""
    path = pricing_file_path(root)
    state = _default_pricing_state()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state["sync_enabled"] = bool(raw.get("sync_enabled", False))
                scope = str(raw.get("sync_scope") or "common")
                state["sync_scope"] = scope if scope in ("common", "all", "custom") else "common"
                sel = raw.get("selected_providers")
                if isinstance(sel, list):
                    state["selected_providers"] = [str(p) for p in sel if str(p).strip()]
                state["last_synced_at"] = raw.get("last_synced_at")
                raw_models = raw.get("models")
                if isinstance(raw_models, dict):
                    state["models"] = {
                        str(mid): _normalize_model_entry(str(mid), mval)
                        for mid, mval in raw_models.items()
                        if isinstance(mval, dict)
                    }
        except Exception:
            pass
    return state


def save_pricing_state(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    """Persist model pricing state to .kb-cli/model_pricing.json."""
    path = pricing_file_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized_models = {
        str(mid): _normalize_model_entry(str(mid), mval)
        for mid, mval in (state.get("models") or {}).items()
        if isinstance(mval, dict)
    }
    payload = {
        "sync_enabled": bool(state.get("sync_enabled", False)),
        "sync_scope": state.get("sync_scope") if state.get("sync_scope") in ("common", "all", "custom") else "common",
        "selected_providers": [str(p) for p in (state.get("selected_providers") or []) if str(p).strip()],
        "last_synced_at": state.get("last_synced_at"),
        "models": normalized_models,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def fetch_models_dev_raw(url: str = MODELS_DEV_API_URL, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and briefly cache the models.dev API JSON catalog."""
    now = time.monotonic()
    if (
        not force_refresh
        and url == MODELS_DEV_API_URL
        and _CATALOG_CACHE["data"] is not None
        and (now - float(_CATALOG_CACHE["fetched_at"])) < _CATALOG_TTL_SEC
    ):
        return _CATALOG_CACHE["data"]

    req = urllib.request.Request(url, headers={"User-Agent": "kb-cli/1.1"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw_bytes = resp.read()
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("models.dev API response is not a JSON object.")

    if url == MODELS_DEV_API_URL:
        _CATALOG_CACHE["data"] = data
        _CATALOG_CACHE["fetched_at"] = now
    return data


def _extract_catalog_entries(
    raw_catalog: dict[str, Any],
    *,
    provider_filter: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract normalized model pricing entries from models.dev catalog."""
    entries: list[dict[str, Any]] = []
    for prov_id, prov_obj in raw_catalog.items():
        if not isinstance(prov_obj, dict):
            continue
        if provider_filter is not None and prov_id not in provider_filter:
            continue
        prov_name = str(prov_obj.get("name") or prov_id)
        models_obj = prov_obj.get("models")
        if not isinstance(models_obj, dict):
            continue
        for mid, mobj in models_obj.items():
            if not isinstance(mobj, dict):
                continue
            cost = mobj.get("cost")
            if not isinstance(cost, dict):
                continue
            inp = float(cost.get("input") or 0.0)
            out = float(cost.get("output") or 0.0)
            cr = float(cost.get("cache_read") or 0.0)
            cw = float(cost.get("cache_write") or 0.0)
            if inp == 0.0 and out == 0.0 and cr == 0.0 and cw == 0.0:
                continue
            entries.append(
                {
                    "id": str(mobj.get("id") or mid).strip(),
                    "name": str(mobj.get("name") or mid).strip(),
                    "provider": str(prov_id),
                    "provider_name": prov_name,
                    "input": inp,
                    "output": out,
                    "cache_read": cr,
                    "cache_write": cw,
                }
            )
    return entries


def _deduplicate_entries(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Deduplicate catalog entries by model id, preferring direct/common providers."""
    best: dict[str, dict[str, Any]] = {}
    for entry in entries:
        mid = entry["id"]
        if mid not in best:
            best[mid] = entry
            continue
        cur_prio = _PROVIDER_PRIORITY.get(best[mid]["provider"], 999)
        new_prio = _PROVIDER_PRIORITY.get(entry["provider"], 999)
        if new_prio < cur_prio:
            best[mid] = entry
    return best


def get_models_dev_catalog(
    *,
    force_refresh: bool = False,
    url: str = MODELS_DEV_API_URL,
) -> dict[str, Any]:
    """Return summarized provider list and deduplicated model entries from models.dev."""
    raw_catalog = fetch_models_dev_raw(url=url, force_refresh=force_refresh)
    providers: list[dict[str, Any]] = []
    for prov_id, prov_obj in raw_catalog.items():
        if not isinstance(prov_obj, dict):
            continue
        models_obj = prov_obj.get("models")
        if not isinstance(models_obj, dict):
            continue
        priced_count = sum(
            1
            for m in models_obj.values()
            if isinstance(m, dict)
            and isinstance(m.get("cost"), dict)
            and any(float(m["cost"].get(k) or 0.0) > 0 for k in ("input", "output", "cache_read", "cache_write"))
        )
        if priced_count > 0:
            providers.append(
                {
                    "id": str(prov_id),
                    "name": str(prov_obj.get("name") or prov_id),
                    "model_count": priced_count,
                    "is_common": prov_id in _PROVIDER_PRIORITY,
                }
            )
    providers.sort(key=lambda p: (_PROVIDER_PRIORITY.get(p["id"], 999), p["name"].lower()))
    all_entries = _extract_catalog_entries(raw_catalog)
    return {
        "providers": providers,
        "models": list(_deduplicate_entries(all_entries).values()),
    }


def sync_models_dev_pricing(
    root: Path,
    *,
    sync_scope: str | None = None,
    selected_providers: list[str] | None = None,
    url: str = MODELS_DEV_API_URL,
) -> dict[str, Any]:
    """Fetch models.dev pricing and merge into workspace model_pricing.json."""
    state = load_pricing_state(root)
    if sync_scope in ("common", "all", "custom"):
        state["sync_scope"] = sync_scope
    if selected_providers is not None:
        state["selected_providers"] = [str(p) for p in selected_providers if str(p).strip()]

    scope = state["sync_scope"]
    if scope == "common":
        provider_filter: set[str] | None = set(COMMON_PROVIDERS)
    elif scope == "custom":
        provider_filter = set(state.get("selected_providers") or [])
    else:
        provider_filter = None

    raw_catalog = fetch_models_dev_raw(url=url, force_refresh=True)
    entries = _extract_catalog_entries(raw_catalog, provider_filter=provider_filter)
    deduped = _deduplicate_entries(entries)

    now_iso = utc_now_iso()
    models_map = dict(state.get("models") or {})
    added = 0
    updated = 0

    for mid, entry in deduped.items():
        existing = models_map.get(mid)
        if existing and existing.get("source") == "custom":
            # Preserve user-customized prices during sync.
            continue
        new_entry = _normalize_model_entry(
            mid,
            {
                **entry,
                "source": "models.dev",
                "updated_at": now_iso,
            },
        )
        if existing is None:
            added += 1
        else:
            updated += 1
        models_map[mid] = new_entry

    state["models"] = models_map
    state["last_synced_at"] = now_iso
    saved = save_pricing_state(root, state)
    return {
        "state": saved,
        "added": added,
        "updated": updated,
        "total": len(saved["models"]),
    }


def import_models_to_pricing(root: Path, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Import selected model pricing entries into .kb-cli/model_pricing.json."""
    state = load_pricing_state(root)
    models_map = dict(state.get("models") or {})
    now_iso = utc_now_iso()
    imported = 0
    for item in items:
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        models_map[mid] = _normalize_model_entry(
            mid,
            {
                **item,
                "source": item.get("source") or "models.dev",
                "updated_at": now_iso,
            },
        )
        imported += 1
    state["models"] = models_map
    saved = save_pricing_state(root, state)
    return {"state": saved, "imported": imported}


def upsert_model_pricing(root: Path, item: dict[str, Any]) -> dict[str, Any]:
    """Create or update a single model pricing entry."""
    mid = str(item.get("id") or "").strip()
    if not mid:
        raise ValueError("Model id is required.")
    state = load_pricing_state(root)
    models_map = dict(state.get("models") or {})
    models_map[mid] = _normalize_model_entry(
        mid,
        {
            **item,
            "source": item.get("source") or "custom",
            "updated_at": utc_now_iso(),
        },
    )
    state["models"] = models_map
    return save_pricing_state(root, state)


def delete_model_pricing(root: Path, model_id: str) -> dict[str, Any]:
    """Delete a model pricing entry by id."""
    state = load_pricing_state(root)
    models_map = dict(state.get("models") or {})
    removed = models_map.pop(model_id, None) is not None
    state["models"] = models_map
    saved = save_pricing_state(root, state)
    return {"state": saved, "removed": removed}


def update_pricing_settings(
    root: Path,
    *,
    sync_enabled: bool | None = None,
    sync_scope: str | None = None,
    selected_providers: list[str] | None = None,
) -> dict[str, Any]:
    """Update sync settings without overwriting existing model prices."""
    state = load_pricing_state(root)
    if sync_enabled is not None:
        state["sync_enabled"] = bool(sync_enabled)
    if sync_scope in ("common", "all", "custom"):
        state["sync_scope"] = sync_scope
    if selected_providers is not None:
        state["selected_providers"] = [str(p) for p in selected_providers if str(p).strip()]
    return save_pricing_state(root, state)


def match_model_pricing(model: str | None, models_map: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve pricing entry for a job's model string (supporting 'provider/model' prefixes)."""
    if not model or not models_map:
        return None
    raw = str(model).strip()
    if not raw:
        return None

    candidates = [raw]
    if "/" in raw:
        candidates.append(raw.split("/", 1)[1].strip())

    for cand in candidates:
        if cand in models_map:
            return models_map[cand]

    lower_map = {k.lower(): v for k, v in models_map.items()}
    for cand in candidates:
        found = lower_map.get(cand.lower())
        if found is not None:
            return found

    return None


def calculate_job_cost(
    model: str | None,
    usage: dict[str, Any] | None,
    models_map: dict[str, dict[str, Any]],
) -> tuple[float | None, str | None]:
    """Return (cost_usd, cost_source) for an extraction job, or (None, None) if unavailable."""
    if not isinstance(usage, dict) or not usage:
        return None, None

    reported_cost = usage.get("cost")
    if isinstance(reported_cost, (int, float)) and float(reported_cost) > 0:
        return round(float(reported_cost), 6), "reported"

    price = match_model_pricing(model, models_map)
    if price is None:
        return None, None

    inp = float(usage.get("input_tokens") or 0)
    out = float(usage.get("output_tokens") or 0)
    cr = float(usage.get("cache_read_tokens") or 0)
    cw = float(usage.get("cache_write_tokens") or 0)
    if inp == 0 and out == 0 and cr == 0 and cw == 0:
        return None, None

    cost = (
        inp * float(price.get("input") or 0.0)
        + out * float(price.get("output") or 0.0)
        + cr * float(price.get("cache_read") or 0.0)
        + cw * float(price.get("cache_write") or 0.0)
    ) / 1_000_000.0
    return round(cost, 6), "pricing"
