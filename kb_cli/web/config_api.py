"""HTTP API router for the YAML Config Center."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from kb_cli.core.envelope import KBError
from kb_cli.core.extraction.verify import verify_extraction_profile
from kb_cli.web.config_center import (
    CONFIG_FILES,
    get_config_state,
    save_config_patch,
    validate_config_draft,
)

router = APIRouter(prefix="/api/config", tags=["config"])


class ConfigValidateRequest(BaseModel):
    expected_config_revision: str | None = None
    data: dict[str, Any] | None = None
    patch: dict[str, Any] | None = None


class ConfigPatchRequest(BaseModel):
    expected_config_revision: str
    data: dict[str, Any] | None = None
    patch: dict[str, Any] | None = None


class ExtractionVerifyRequest(BaseModel):
    profile_id: str
    profile: dict[str, Any]
    probe_live: bool = False


def _root(request: Request) -> Path:
    return Path(request.app.state.workspace_root)


def _check_config_id(config_id: str) -> None:
    if config_id not in CONFIG_FILES:
        raise HTTPException(
            status_code=404,
            detail={"code": "CONFIG_NOT_FOUND", "message": f"Unknown config_id '{config_id}'. Expected one of {list(CONFIG_FILES)}."},
        )


@router.post("/extraction/verify")
def api_verify_extraction_profile(request: Request, body: ExtractionVerifyRequest) -> dict[str, Any]:
    return verify_extraction_profile(
        _root(request),
        profile_id=body.profile_id,
        profile=body.profile,
        probe_live=body.probe_live,
    )


@router.get("/{config_id}")
def api_get_config(request: Request, config_id: str) -> dict[str, Any]:
    _check_config_id(config_id)
    return get_config_state(_root(request), config_id)


@router.post("/{config_id}/validate")
def api_validate_config(request: Request, config_id: str, body: ConfigValidateRequest) -> dict[str, Any]:
    _check_config_id(config_id)
    return validate_config_draft(
        _root(request),
        config_id,
        data=body.data,
        patch=body.patch,
        expected_config_revision=body.expected_config_revision,
    )


@router.patch("/{config_id}")
def api_patch_config(request: Request, config_id: str, body: ConfigPatchRequest) -> dict[str, Any]:
    _check_config_id(config_id)
    try:
        return save_config_patch(
            _root(request),
            config_id,
            expected_config_revision=body.expected_config_revision,
            data=body.data,
            patch=body.patch,
        )
    except KBError as exc:
        if exc.code == "CONFIG_REVISION_CONFLICT":
            raise HTTPException(status_code=409, detail={"code": exc.code, "message": exc.message, **(exc.details or {})})
        if exc.code == "CONFIG_VALIDATION_FAILED":
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": exc.message, **(exc.details or {})})
        raise
