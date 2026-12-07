"""Standardized CLI JSON envelope, error types, and exit codes."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import typer

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_VALIDATION_FAILED = 2
EXIT_MERGE_CONFLICT = 3


@dataclass
class KBError(Exception):
    """Structured domain error carrying a machine-readable code and exit code."""

    code: str
    message: str
    exit_code: int = EXIT_ERROR
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload


def make_envelope(
    *,
    ok: bool,
    command: str,
    generation_id: int | None = None,
    degraded_sources: list[dict[str, Any]] | None = None,
    data: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the standard JSON response envelope."""
    return {
        "ok": ok,
        "command": command,
        "generation_id": generation_id,
        "degraded_sources": degraded_sources if degraded_sources is not None else [],
        "data": data if data is not None else {},
        "warnings": warnings if warnings is not None else [],
        "errors": errors if errors is not None else [],
    }


def emit_response(
    *,
    json_mode: bool,
    command: str,
    ok: bool = True,
    generation_id: int | None = None,
    degraded_sources: list[dict[str, Any]] | None = None,
    data: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    errors: list[dict[str, Any]] | None = None,
    human_text: str | None = None,
    exit_code: int = EXIT_OK,
) -> None:
    """Print CLI output in JSON or human-readable form and exit with exit_code."""
    if json_mode:
        envelope = make_envelope(
            ok=ok,
            command=command,
            generation_id=generation_id,
            degraded_sources=degraded_sources,
            data=data,
            warnings=warnings,
            errors=errors,
        )
        typer.echo(json.dumps(envelope, ensure_ascii=False, indent=2))
    else:
        if human_text:
            typer.echo(human_text)
        elif not ok and errors:
            for err in errors:
                typer.echo(f"ERROR [{err.get('code', 'ERROR')}]: {err.get('message', '')}", err=True)
        for w in warnings or []:
            typer.echo(f"WARNING: {w}", err=True)

    if exit_code != EXIT_OK:
        raise typer.Exit(code=exit_code)
