"""HTTP API router for Model Pricing & models.dev synchronization."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from kb_cli.core.pricing import (
    COMMON_PROVIDERS,
    delete_model_pricing,
    get_models_dev_catalog,
    import_models_to_pricing,
    load_pricing_state,
    sync_models_dev_pricing,
    update_pricing_settings,
    upsert_model_pricing,
)

router = APIRouter(prefix="/api/pricing", tags=["pricing"])


def _root(request: Request) -> Path:
    return Path(request.app.state.workspace_root)


class PricingSettingsRequest(BaseModel):
    sync_enabled: bool | None = None
    sync_scope: str | None = None
    selected_providers: list[str] | None = None


class PricingSyncRequest(BaseModel):
    sync_scope: str | None = None
    selected_providers: list[str] | None = None


class ModelPricingItem(BaseModel):
    id: str = Field(..., min_length=1)
    name: str = ""
    provider: str = ""
    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    source: str | None = None


class PricingImportRequest(BaseModel):
    models: list[ModelPricingItem] = Field(default_factory=list)


@router.get("")
def api_get_pricing(request: Request) -> dict[str, Any]:
    state = load_pricing_state(_root(request))
    return {
        **state,
        "common_providers": COMMON_PROVIDERS,
    }


@router.patch("/settings")
def api_update_pricing_settings(request: Request, body: PricingSettingsRequest) -> dict[str, Any]:
    state = update_pricing_settings(
        _root(request),
        sync_enabled=body.sync_enabled,
        sync_scope=body.sync_scope,
        selected_providers=body.selected_providers,
    )
    return {
        **state,
        "common_providers": COMMON_PROVIDERS,
    }


@router.post("/sync")
def api_sync_pricing(request: Request, body: PricingSyncRequest | None = None) -> dict[str, Any]:
    try:
        result = sync_models_dev_pricing(
            _root(request),
            sync_scope=body.sync_scope if body else None,
            selected_providers=body.selected_providers if body else None,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={"code": "MODELS_DEV_SYNC_FAILED", "message": f"同步 models.dev 失败: {exc}"},
        )
    return {
        "ok": True,
        "added": result["added"],
        "updated": result["updated"],
        "total": result["total"],
        **result["state"],
        "common_providers": COMMON_PROVIDERS,
    }


@router.get("/catalog")
def api_get_models_dev_catalog(force_refresh: bool = False) -> dict[str, Any]:
    try:
        return get_models_dev_catalog(force_refresh=force_refresh)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={"code": "MODELS_DEV_FETCH_FAILED", "message": f"获取 models.dev 目录失败: {exc}"},
        )


@router.post("/import")
def api_import_models(request: Request, body: PricingImportRequest) -> dict[str, Any]:
    res = import_models_to_pricing(_root(request), [m.model_dump() for m in body.models])
    return {
        "ok": True,
        "imported": res["imported"],
        **res["state"],
        "common_providers": COMMON_PROVIDERS,
    }


@router.post("/models")
def api_upsert_model(request: Request, body: ModelPricingItem) -> dict[str, Any]:
    try:
        state = upsert_model_pricing(_root(request), body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "INVALID_MODEL_PRICING", "message": str(exc)})
    return {
        "ok": True,
        **state,
        "common_providers": COMMON_PROVIDERS,
    }


@router.delete("/models")
def api_delete_model(request: Request, id: str = Query(..., min_length=1)) -> dict[str, Any]:
    res = delete_model_pricing(_root(request), id)
    return {
        "ok": True,
        "removed": res["removed"],
        **res["state"],
        "common_providers": COMMON_PROVIDERS,
    }
