#!/usr/bin/env python3
"""Verify (and optionally normalize quotes in) candidate.json against job snapshot inputs."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

VALID_KINDS = {"fact", "conflict", "open_question"}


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
) -> tuple[list[str], int]:
    errors: list[str] = []
    fixed = 0
    if not isinstance(candidate, dict):
        return ["Candidate output must be a JSON object."], 0

    items = candidate.get("items")
    if not isinstance(items, list) or len(items) == 0:
        return ["Candidate output must contain a non-empty 'items' list."], 0

    for idx, item in enumerate(items):
        prefix = f"items[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: item must be an object.")
            continue
        kind = item.get("kind")
        if kind not in VALID_KINDS:
            errors.append(f"{prefix}: invalid kind '{kind}', expected one of {sorted(VALID_KINDS)}.")
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or item.get("body") or "").strip()
        if not title:
            errors.append(f"{prefix}: missing non-empty 'title'.")
        if not content:
            errors.append(f"{prefix}: missing non-empty 'content'.")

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
            iid = str(ev.get("input_id") or "").strip()
            if iid not in inputs_map:
                errors.append(f"{ep}: unknown input_id '{iid}' (available: {sorted(inputs_map.keys())}).")
                continue
            lines = inputs_map[iid]
            try:
                start_line = int(ev.get("start_line"))
                end_line = int(ev.get("end_line"))
            except (TypeError, ValueError):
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

            quote = str(ev.get("quote") or "").strip()
            if not quote:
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

    inputs_map = load_inputs(snap_dir)
    if not inputs_map:
        print(f"ERROR: no snapshot inputs found under {snap_dir / 'inputs'}", file=sys.stderr)
        return 1

    try:
        candidate = json.loads(cand_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"ERROR: invalid JSON in {cand_path}: {exc}", file=sys.stderr)
        return 1

    errors, fixed = verify_candidate(candidate, inputs_map, fix_quotes=args.fix_quotes)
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
