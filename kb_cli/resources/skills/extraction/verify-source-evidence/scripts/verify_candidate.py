#!/usr/bin/env python3
"""Verify (and optionally normalize quotes in) candidate.json against job snapshot inputs."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

VALID_KINDS = {"fact", "conflict", "open_question"}
CONTROLLED_NAMESPACES = ("role", "stage", "ops", "req")
TAG_RE = re.compile(r"^[a-z][a-z0-9_]*:[a-z0-9][a-z0-9_-]*$")


def load_tag_taxonomy(snapshot_dir: Path) -> tuple[dict[str, Any], dict[str, str]]:
    """Load the tag taxonomy/aliases injected into the job snapshot (may be absent)."""
    path = snapshot_dir / "tag_taxonomy.json"
    if not path.is_file():
        return {}, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}
    taxonomy = data.get("tag_taxonomy") or {}
    aliases = {str(k).strip().lower(): str(v).strip() for k, v in (data.get("tag_aliases") or {}).items()}
    return taxonomy, aliases


def normalize_tag(raw: str, aliases: dict[str, str]) -> str | None:
    """Mirror kb_cli.core.tags.normalize_tag for snapshot-isolated agents."""
    text = str(raw or "").strip()
    if not text:
        return None
    alias = aliases.get(text.lower())
    if alias:
        return alias.lower()
    ns, sep, value = text.partition(":")
    if sep:
        ns_norm = ns.strip().lower()
        value_norm = re.sub(r"\s+", "_", value.strip().lower())
        candidate = f"{ns_norm}:{value_norm}"
        return candidate if TAG_RE.match(candidate) else None
    slug = re.sub(r"[^a-z0-9_\u4e00-\u9fff-]", "", re.sub(r"[\s-]+", "_", text.lower())).strip("_")
    return f"topic:{slug}" if slug and TAG_RE.match(f"topic:{slug}") else None


def check_tags(
    values: Any,
    field: str,
    taxonomy: dict[str, Any],
    aliases: dict[str, str],
    errors: list[str],
) -> None:
    if values is None:
        return
    if not isinstance(values, list):
        errors.append(f"{field}: must be a list.")
        return
    for idx, entry in enumerate(values):
        raw = entry.get("tag") if isinstance(entry, dict) else entry
        if isinstance(entry, dict) and not str(raw or "").strip():
            errors.append(f"{field}[{idx}]: object form requires a non-empty 'tag'.")
            continue
        if not isinstance(raw, str):
            errors.append(f"{field}[{idx}]: must be a string or {{tag, confidence, reason}} object.")
            continue
        norm = normalize_tag(raw, aliases)
        if not norm:
            errors.append(f"{field}[{idx}]: invalid tag '{raw}' (expected <namespace>:<value>).")
            continue
        ns, _sep, value = norm.partition(":")
        allowed = ((taxonomy.get(ns) or {}).get("values") or {})
        allowed_keys = set(allowed.keys()) if isinstance(allowed, dict) else set(allowed)
        if ns in CONTROLLED_NAMESPACES and allowed_keys and value not in allowed_keys:
            errors.append(f"{field}[{idx}]: '{value}' is not an allowed value for namespace '{ns}'.")


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def load_inputs(snapshot_dir: Path) -> dict[str, list[str]]:
    inputs_dir = snapshot_dir / "inputs"
    result: dict[str, list[str]] = {}
    if not inputs_dir.is_dir():
        return result
    manifest_path = inputs_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in manifest.get("inputs") or []:
            iid = str(entry.get("input_id") or "").strip()
            rel = str(entry.get("file") or "").strip()
            if iid and rel:
                fpath = snapshot_dir / rel
                if fpath.is_file():
                    result[iid] = fpath.read_text(encoding="utf-8").splitlines()
    for fpath in sorted(inputs_dir.glob("*.md")):
        result.setdefault(fpath.stem, fpath.read_text(encoding="utf-8").splitlines())
    return result


def verify_candidate(
    candidate: Any,
    inputs_map: dict[str, list[str]],
    *,
    fix_quotes: bool = False,
    taxonomy: dict[str, Any] | None = None,
    aliases: dict[str, str] | None = None,
) -> tuple[list[str], int]:
    errors: list[str] = []
    fixed = 0
    taxonomy = taxonomy or {}
    aliases = aliases or {}
    if not isinstance(candidate, dict):
        return ["Candidate output must be a JSON object."], 0
    if candidate.get("schema_version", "1.0") != "1.0":
        return ["Unsupported extraction candidate schema_version. Expected '1.0'."], 0

    items = candidate.get("items")
    if not isinstance(items, list) or len(items) == 0:
        return ["Candidate output must contain a non-empty 'items' list."], 0

    check_tags(candidate.get("suggested_tags"), "suggested_tags", taxonomy, aliases, errors)

    for idx, item in enumerate(items):
        prefix = f"items[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: item must be an object.")
            continue
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in VALID_KINDS:
            errors.append(f"{prefix}: invalid kind '{kind}', expected one of {sorted(VALID_KINDS)}.")
        title = item.get("title")
        content = item.get("content", item.get("body"))
        if not isinstance(title, str) or not title.strip():
            errors.append(f"{prefix}: missing non-empty 'title'.")
        if not isinstance(content, str) or not content.strip():
            errors.append(f"{prefix}: missing non-empty 'content'.")

        check_tags(item.get("tags"), f"{prefix}.tags", taxonomy, aliases, errors)

        evidences = item.get("evidences", [])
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
            iid = ev.get("input_id")
            if not isinstance(iid, str) or iid not in inputs_map:
                errors.append(f"{ep}: unknown input_id '{iid}' (available: {sorted(inputs_map.keys())}).")
                continue
            lines = inputs_map[iid]
            start_line, end_line = ev.get("start_line"), ev.get("end_line")
            if type(start_line) is not int or type(end_line) is not int:
                errors.append(f"{ep}: start_line and end_line must be integers.")
                continue
            if start_line < 1 or end_line < start_line or end_line > len(lines):
                errors.append(f"{ep}: invalid line range {start_line}..{end_line} for '{iid}' (1..{len(lines)}).")
                continue

            slice_lines = lines[start_line - 1 : end_line]
            exact_slice = "\n".join(slice_lines)
            if fix_quotes:
                if ev.get("quote") != exact_slice:
                    ev["quote"] = exact_slice
                    fixed += 1
                continue

            quote = ev.get("quote")
            if not isinstance(quote, str) or not quote.strip():
                errors.append(f"{ep}: missing non-empty 'quote'.")
                continue
            if quote not in exact_slice and _norm_ws(quote) not in _norm_ws(exact_slice):
                errors.append(f"{ep}: quote does not match {iid}:{start_line}-{end_line}.")
    return errors, fixed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify candidate.json against snapshot inputs.")
    parser.add_argument("candidate", nargs="?", default="candidate.json", help="Path to candidate JSON file")
    parser.add_argument("--snapshot-dir", default=".", help="Snapshot directory containing inputs/")
    parser.add_argument("--fix-quotes", action="store_true", help="Normalize each evidence.quote to exact lines")
    args = parser.parse_args(argv)

    snap_dir = Path(args.snapshot_dir).resolve()
    cand_path = Path(args.candidate)
    if not cand_path.is_absolute():
        cand_path = (snap_dir / cand_path).resolve()

    if not cand_path.is_file():
        print(f"ERROR: candidate file not found: {cand_path}", file=sys.stderr)
        return 1

    taxonomy, aliases = load_tag_taxonomy(snap_dir)
    inputs_map = load_inputs(snap_dir)
    if not inputs_map:
        print(f"ERROR: no snapshot inputs found under {snap_dir / 'inputs'}", file=sys.stderr)
        return 1

    try:
        candidate = json.loads(cand_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"ERROR: invalid JSON in {cand_path}: {exc}", file=sys.stderr)
        return 1

    errors, fixed = verify_candidate(
        candidate, inputs_map, fix_quotes=args.fix_quotes, taxonomy=taxonomy, aliases=aliases
    )
    if args.fix_quotes and fixed > 0:
        cand_path.write_text(json.dumps(candidate, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if errors:
        print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    ev_total = sum(len(it.get("evidences") or []) for it in candidate.get("items") or [])
    print(json.dumps({"ok": True, "items": len(candidate["items"]), "evidences": ev_total, "fixed_quotes": fixed}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
