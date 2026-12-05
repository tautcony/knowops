"""Candidate output validator (snapshot citation/line-number verification & redaction) and section renderer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kb_cli.core.extraction.state import ENH_END, ENH_START
from kb_cli.core.envelope import EXIT_VALIDATION_FAILED, KBError
from kb_cli.core.redact import detect_unredacted_secrets
from kb_cli.core.tags import normalize_tag, validate_tag

_VALID_KINDS = {"fact", "conflict", "open_question"}
VALID_RELATION_TYPES = {
    "implements",
    "depends_on",
    "references",
    "uses_config",
    "reads_table",
    "writes_table",
    "tests",
    "causes",
    "resolves",
    "supersedes",
}


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _raw_tag_value(entry: Any) -> tuple[str, float | None, str | None]:
    if isinstance(entry, dict):
        raw = str(entry.get("tag") or "").strip()
        conf = entry.get("confidence")
        reason = entry.get("reason")
        return (
            raw,
            float(conf) if isinstance(conf, (int, float)) else None,
            str(reason) if reason else None,
        )
    return str(entry or "").strip(), None, None


def collect_suggested_tags(
    candidate: dict[str, Any],
    taxonomy: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Normalize ``suggested_tags`` (and per-item ``tags``) into llm_tags + tag details."""
    tags: list[str] = []
    details: list[dict[str, Any]] = []

    def _add(raw: Any) -> None:
        value, conf, reason = _raw_tag_value(raw)
        norm = normalize_tag(value, taxonomy)
        if not norm:
            return
        if norm not in tags:
            tags.append(norm)
        detail: dict[str, Any] = {"tag": norm}
        if conf is not None:
            detail["confidence"] = max(0.0, min(1.0, conf))
        if reason:
            detail["reason"] = reason
        if len(detail) > 1 and not any(d["tag"] == norm for d in details):
            details.append(detail)

    for entry in candidate.get("suggested_tags") or []:
        _add(entry)
    for item in candidate.get("items") or []:
        if isinstance(item, dict):
            for entry in item.get("tags") or []:
                _add(entry)
    return tags, details


def _validate_tag_list(
    values: Any,
    field: str,
    taxonomy: dict[str, Any] | None,
    errors: list[str],
) -> None:
    if values is None:
        return
    if not isinstance(values, list):
        errors.append(f"{field}: must be a list.")
        return
    for idx, entry in enumerate(values):
        if isinstance(entry, dict):
            if not isinstance(entry.get("tag"), str) or not entry["tag"].strip():
                errors.append(f"{field}[{idx}]: object form requires a non-empty 'tag'.")
                continue
            confidence = entry.get("confidence")
            if confidence is not None and (type(confidence) not in (int, float) or not 0 <= confidence <= 1):
                errors.append(f"{field}[{idx}].confidence: must be a number from 0 to 1.")
            if (reason := entry.get("reason")) is not None:
                if not isinstance(reason, str):
                    errors.append(f"{field}[{idx}].reason: must be a string.")
                elif detect_unredacted_secrets(reason):
                    errors.append(f"{field}[{idx}].reason: unredacted secret detected.")
        elif not isinstance(entry, str):
            errors.append(f"{field}[{idx}]: must be a string or {{tag, confidence, reason}} object.")
            continue
        raw, _conf, _reason = _raw_tag_value(entry)
        ok, _norm, reason = validate_tag(raw, taxonomy)
        if not ok:
            errors.append(f"{field}[{idx}]: invalid tag '{raw}' ({reason}).")
            continue
        if detect_unredacted_secrets(raw):
            errors.append(f"{field}[{idx}]: unredacted secret detected in tag.")


def _validate_relation_list(values: Any, field: str, errors: list[str]) -> None:
    if values is None:
        return
    if not isinstance(values, list):
        errors.append(f"{field}: must be a list.")
        return
    for idx, entry in enumerate(values):
        ep = f"{field}[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{ep}: must be an object.")
            continue
        rel_type = str(entry.get("type") or "").strip()
        if rel_type not in VALID_RELATION_TYPES:
            errors.append(f"{ep}.type: invalid relation type '{rel_type}'.")
        target = entry.get("target_doc_id")
        if not isinstance(target, str) or not target.strip():
            errors.append(f"{ep}.target_doc_id: must be a non-empty string.")
        elif detect_unredacted_secrets(target):
            errors.append(f"{ep}.target_doc_id: unredacted secret detected.")
        note = entry.get("note")
        if note is not None and not isinstance(note, str):
            errors.append(f"{ep}.note: must be a string or null.")
        elif isinstance(note, str) and detect_unredacted_secrets(note):
            errors.append(f"{ep}.note: unredacted secret detected.")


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


def validate_candidate(
    candidate: dict[str, Any],
    inputs_map: dict[str, list[str]],
    taxonomy: dict[str, Any] | None = None,
    *,
    require_evidence: bool = True,
) -> list[str]:
    """Validate candidate JSON against evidence snapshots, tag rules, and redaction rules.

    `taxonomy` is optional for backward compatibility; when provided, `suggested_tags`
    and per-item `tags` are validated against the controlled tag namespaces.

    Returns a list of error strings (empty if valid).
    """
    errors: list[str] = []
    if not isinstance(candidate, dict):
        return ["Candidate output must be a JSON object."]
    if candidate.get("schema_version", "1.0") != "1.0":
        return ["Unsupported extraction candidate schema_version. Expected '1.0'."]

    items = candidate.get("items")
    if not isinstance(items, list) or len(items) == 0:
        return ["Candidate output must contain a non-empty 'items' list."]

    _validate_tag_list(candidate.get("suggested_tags"), "suggested_tags", taxonomy, errors)
    _validate_relation_list(candidate.get("suggested_relations"), "suggested_relations", errors)

    for idx, item in enumerate(items):
        prefix = f"items[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: item must be an object.")
            continue
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in _VALID_KINDS:
            errors.append(f"{prefix}: invalid kind '{kind}', expected one of {sorted(_VALID_KINDS)}.")
        title = item.get("title")
        content = item.get("content", item.get("body"))
        for field_name, text_val in (("title", title), ("content", content)):
            if not isinstance(text_val, str) or not text_val.strip():
                errors.append(f"{prefix}: missing non-empty string '{field_name}'.")
                continue
            leaks = detect_unredacted_secrets(text_val)
            if leaks:
                errors.append(f"{prefix}.{field_name}: unredacted secret detected ({leaks[0].rule_type}).")

        _validate_tag_list(item.get("tags"), f"{prefix}.tags", taxonomy, errors)

        evidences = item.get("evidences", [])
        if not isinstance(evidences, list):
            errors.append(f"{prefix}: 'evidences' must be a list.")
            continue
        if require_evidence and kind in ("fact", "conflict") and not evidences:
            errors.append(f"{prefix}: '{kind}' requires at least one evidence citation.")

        for e_idx, ev in enumerate(evidences):
            ep = f"{prefix}.evidences[{e_idx}]"
            if not isinstance(ev, dict):
                errors.append(f"{ep}: evidence must be an object.")
                continue
            input_id = ev.get("input_id")
            if not isinstance(input_id, str) or input_id not in inputs_map:
                errors.append(f"{ep}: unknown input_id '{input_id}'.")
                continue
            lines = inputs_map[input_id]
            s_line, e_line = ev.get("start_line"), ev.get("end_line")
            if type(s_line) is not int or type(e_line) is not int:
                errors.append(f"{ep}: start_line and end_line must be integers.")
                continue
            if s_line < 1 or e_line < s_line or e_line > len(lines):
                errors.append(f"{ep}: line range {s_line}-{e_line} out of bounds for '{input_id}' (1-{len(lines)}).")
                continue
            quote = ev.get("quote")
            if not isinstance(quote, str) or not quote.strip():
                errors.append(f"{ep}: missing non-empty 'quote'.")
                continue
            slice_text = "\n".join(lines[s_line - 1 : e_line])
            if _norm_ws(quote) not in _norm_ws(slice_text):
                errors.append(f"{ep}: quote does not match lines {s_line}-{e_line} of '{input_id}'.")
            leaks = detect_unredacted_secrets(quote)
            if leaks:
                errors.append(f"{ep}.quote: unredacted secret detected ({leaks[0].rule_type}).")

    return errors


def assert_valid_candidate(
    candidate: dict[str, Any],
    inputs_map: dict[str, list[str]],
    taxonomy: dict[str, Any] | None = None,
    *,
    require_evidence: bool = True,
) -> None:
    errs = validate_candidate(candidate, inputs_map, taxonomy, require_evidence=require_evidence)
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
