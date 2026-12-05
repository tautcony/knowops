"""Backward-compatible shim re-exporting from agent_adapter and acp_client."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from kb_cli.core.extraction.acp_client import build_acp_skill_section as _build_acp_skill_section
from kb_cli.core.extraction.acp_client import run_acp_session as run_acp_agent
from kb_cli.core.extraction.agent_adapter import (
    AgentExecutionError as PiExecutionError,
    AgentRunResult as PiRunResult,
    build_extraction_prompt as build_pi_prompt,
    build_pi_cli_command as build_pi_command,
    extract_candidate_from_event as _extract_candidate_from_event,
    extract_json_from_text as _extract_json_from_text,
    extract_text_from_content as _extract_text_from_content,
    resolve_agent_command,
    run_agent,
)


def run_pi_agent(
    *,
    snapshot_dir: Path,
    model: str,
    prompt: str,
    skill_files: list[Path],
    cwd: Path | None = None,
    timeout_sec: int = 1800,
    pi_bin: str | None = None,
    agent: str = "pi",
    provider: str = "",
    thinking: str = "",
    system_prompt: str = "",
    tools: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval_sec: float = 15.0,
) -> PiRunResult:
    """Legacy wrapper delegating to agent_adapter.run_agent (defaults agent='pi' for legacy callers)."""
    return run_agent(
        snapshot_dir=snapshot_dir,
        cwd=cwd,
        model=model,
        prompt=prompt,
        skill_files=skill_files,
        timeout_sec=timeout_sec,
        agent_bin=pi_bin,
        agent=agent,
        provider=provider,
        thinking=thinking,
        system_prompt=system_prompt,
        tools=tools,
        on_event=on_event,
        on_heartbeat=on_heartbeat,
        heartbeat_interval_sec=heartbeat_interval_sec,
    )


__all__ = [
    "PiExecutionError",
    "PiRunResult",
    "_build_acp_skill_section",
    "_extract_candidate_from_event",
    "_extract_json_from_text",
    "_extract_text_from_content",
    "build_pi_command",
    "build_pi_prompt",
    "resolve_agent_command",
    "run_acp_agent",
    "run_pi_agent",
]
