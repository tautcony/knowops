"""Candidate output validator (snapshot citation/line-number verification & redaction) and section renderer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kb_cli.core.extraction.state import ENH_END, ENH_START
from kb_cli.core.envelope import EXIT_VALIDATION_FAILED, KBError
from kb_cli.core.redact import detect_unredacted_secrets

_VALID_KINDS = {"fact", "conflict", "open_question"}


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def load_snapshot_inputs(snapshot_dir: Path) -> dict[str, list[str]]:
    """Load all snapshot input files (inputs/*.md and entries declared in manifest.json) as 1-based line lists."""
    inputs_dir = snapshot_dir / "inputs"
    result: dict[str, list[str]] = {}
    if not inputs_dir.is_dir():
        return result
    manifest_path = inputs_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in manifest.get("inputs") or []:
                iid = str(item.get("input_id") or "").strip()
                rel = str(item.get("file") or "").strip()
                if iid and rel:
                    fpath = snapshot_dir / rel
                    if fpath.is_file():
                        result[iid] = fpath.read_text(encoding="utf-8").splitlines()
        except Exception:
            pass
    for fpath in sorted(inputs_dir.glob("*.md")):
        input_id = fpath.stem
        result.setdefault(input_id, fpath.read_text(encoding="utf-8").splitlines())
    return result


def validate_candidate(candidate: dict[str, Any], inputs_map: dict[str, list[str]]) -> list[str]:
    """Validate candidate JSON against evidence snapshots and redaction rules.

    Returns a list of error strings (empty if valid).
    """
    errors: list[str] = []
    if not isinstance(candidate, dict):
        return ["Candidate output must be a JSON object."]

    items = candidate.get("items")
    if not isinstance(items, list) or len(items) == 0:
        return ["Candidate output must contain a non-empty 'items' list."]

    for idx, item in enumerate(items):
        prefix = f"items[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: item must be an object.")
            continue
        kind = item.get("kind")
        if kind not in _VALID_KINDS:
            errors.append(f"{prefix}: invalid kind '{kind}', expected one of {sorted(_VALID_KINDS)}.")
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or item.get("body") or "").strip()
        if not title:
            errors.append(f"{prefix}: missing non-empty 'title'.")
        if not content:
            errors.append(f"{prefix}: missing non-empty 'content'.")

        for field_name, text_val in (("title", title), ("content", content)):
            leaks = detect_unredacted_secrets(text_val)
            if leaks:
                errors.append(f"{prefix}.{field_name}: unredacted secret detected ({leaks[0].rule_type}).")

        evidences = item.get("evidences") or []
        if kind in ("fact", "conflict") and (not isinstance(evidences, list) or len(evidences) == 0):
            errors.append(f"{prefix}: '{kind}' requires at least one evidence citation.")
            continue
        if not isinstance(evidences, list):
            errors.append(f"{prefix}: 'evidences' must be a list.")
            continue

        for e_idx, ev in enumerate(evidences):
            ep = f"{prefix}.evidences[{e_idx}]"
            if not isinstance(ev, dict):
                errors.append(f"{ep}: evidence must be an object.")
                continue
            input_id = str(ev.get("input_id") or "").strip()
            if input_id not in inputs_map:
                errors.append(f"{ep}: unknown input_id '{input_id}'.")
                continue
            lines = inputs_map[input_id]
            try:
                s_line = int(ev.get("start_line", 0))
                e_line = int(ev.get("end_line", 0))
            except Exception:
                errors.append(f"{ep}: start_line and end_line must be integers.")
                continue
            if s_line < 1 or e_line < s_line or e_line > len(lines):
                errors.append(f"{ep}: line range {s_line}-{e_line} out of bounds for '{input_id}' (1-{len(lines)}).")
                continue
            quote = str(ev.get("quote") or "").strip()
            if not quote:
                errors.append(f"{ep}: missing non-empty 'quote'.")
                continue
            slice_text = "\n".join(lines[s_line - 1 : e_line])
            if _norm_ws(quote) not in _norm_ws(slice_text):
                errors.append(f"{ep}: quote does not match lines {s_line}-{e_line} of '{input_id}'.")
            leaks = detect_unredacted_secrets(quote)
            if leaks:
                errors.append(f"{ep}.quote: unredacted secret detected ({leaks[0].rule_type}).")

    return errors


def assert_valid_candidate(candidate: dict[str, Any], inputs_map: dict[str, list[str]]) -> None:
    errs = validate_candidate(candidate, inputs_map)
    if errs:
        raise KBError(
            code="EXTRACTMENT_VALIDATION_FAILED",
            message="; ".join(errs[:5]),
            exit_code=EXIT_VALIDATION_FAILED,
            details={"errors": errs},
        )


def render_extraction_section(
    candidate: dict[str, Any],
    *,
    job_id: str,
    profile_id: str,
    profile_version: str,
    doc_id: str,
    base_fingerprint: str,
) -> str:
    """Render deterministic <!-- kb-cli:extraction:start/end --> Markdown block."""
    lines: list[str] = [
        ENH_START,
        "## Agent 知识提炼",
        "",
        f"> 任务 `{job_id}` · 配置 `{profile_id}` (`{profile_version[:19]}`) · 文档 `{doc_id}` · 基线 `{base_fingerprint[:19]}`",
        "",
    ]

    kind_labels = {
        "fact": "业务规则与约束",
        "conflict": "资料冲突",
        "open_question": "待确认项",
    }
    items = candidate.get("items") or []
    for kind in ("fact", "conflict", "open_question"):
        group = [it for it in items if it.get("kind") == kind]
        if not group:
            continue
        lines.append(f"### {kind_labels[kind]}")
        lines.append("")
        for it in group:
            title = str(it.get("title") or "").strip()
            content = str(it.get("content") or it.get("body") or "").strip()
            lines.append(f"- **{title}**：{content}")
            for ev in it.get("evidences") or []:
                iid = ev.get("input_id", "primary")
                sl = ev.get("start_line", 1)
                el = ev.get("end_line", sl)
                quote = " ".join(str(ev.get("quote") or "").split())
                lines.append(f"  - 依据：`{iid}` L{sl}-L{el} — \"{quote}\"")
        lines.append("")

    lines.append(ENH_END)
    return "\n".join(lines)
