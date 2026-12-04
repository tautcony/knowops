"""Read-only quality gate validation against meta.schema.json, taxonomy.yaml, relations, sections, and secrets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema

from kb_cli.core.config import load_meta_schema, load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_VALIDATION_FAILED, KBError
from kb_cli.core.redact import detect_unredacted_secrets


def _collect_all_doc_dirs(root: Path, doc_id: str | None = None) -> list[Path]:
    docs_root = root / "kb" / "docs"
    if not docs_root.is_dir():
        return []
    if doc_id:
        ddir = find_doc_dir(root, doc_id)
        return [ddir] if ddir else []
    return sorted(p.parent for p in docs_root.glob("*/*/*/doc.meta.json"))


def _tag_arrays(meta: dict[str, Any]) -> dict[str, list[str]]:
    """Collect every tag-bearing array so tag values get the same secret scan as doc.md."""
    curated = meta.get("curated") or {}
    arrays = {
        "tags": list(meta.get("tags") or []),
        "llm_tags": list(meta.get("llm_tags") or []),
        "llm_tag_details": [str(d.get("tag")) for d in (meta.get("llm_tag_details") or []) if isinstance(d, dict)],
        "curated.extra_tags": list(curated.get("extra_tags") or []),
        "curated.excluded_tags": list(curated.get("excluded_tags") or []),
    }
    return {k: [str(v) for v in vals if v] for k, vals in arrays.items()}


def validate_docs(
    root: Path,
    *,
    doc_id: str | None = None,
    strict: bool = False,
    candidates: dict[str, tuple[dict[str, Any], str]] | None = None,
) -> dict[str, Any]:
    """Validate documents in strict read-only mode and write reports/validation-report.json."""
    schema = load_meta_schema(root)
    taxonomy = load_taxonomy(root)
    categories_map = taxonomy.get("categories") or {}

    candidates = candidates or {}
    directories = {d.name: d for d in _collect_all_doc_dirs(root)}
    if doc_id and (directory := find_doc_dir(root, doc_id)):
        directories[doc_id] = directory
    existing_doc_ids = directories.keys() | candidates.keys()
    target_ids = sorted(existing_doc_ids & {doc_id} if doc_id else existing_doc_ids)

    violations: list[dict[str, Any]] = []
    checked_count = 0

    for did in target_ids:
        checked_count += 1
        if did in candidates:
            meta, md_text = candidates[did]
        else:
            ddir = directories[did]
            meta_path = ddir / "doc.meta.json"
            md_path = ddir / "doc.md"

            if not meta_path.is_file():
                violations.append({"doc_id": did, "rule": "missing_meta", "message": "Missing doc.meta.json"})
                continue
            if not md_path.is_file():
                violations.append({"doc_id": did, "rule": "missing_md", "message": "Missing doc.md"})
                continue

            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                violations.append({"doc_id": did, "rule": "invalid_json", "message": f"Invalid JSON: {exc}"})
                continue
            md_text = md_path.read_text(encoding="utf-8")

        # 1. JSON Schema validation
        try:
            jsonschema.validate(instance=meta, schema=schema)
        except jsonschema.ValidationError as exc:
            violations.append(
                {
                    "doc_id": did,
                    "rule": "meta_schema",
                    "message": f"Schema error at {list(exc.path)}: {exc.message}",
                }
            )

        # 2. Taxonomy category + scenario combination
        cat = meta.get("category")
        scn = meta.get("scenario")
        cat_cfg = categories_map.get(cat)
        if not cat_cfg or scn not in (cat_cfg.get("scenarios") or {}):
            violations.append(
                {
                    "doc_id": did,
                    "rule": "taxonomy_invalid_pair",
                    "message": f"Invalid category/scenario combination: '{cat}' / '{scn}'",
                }
            )

        # 3. source.git presence when source_type == "git"
        src = meta.get("source") or {}
        if src.get("source_type") == "git" and not src.get("git"):
            violations.append(
                {
                    "doc_id": did,
                    "rule": "missing_git_coords",
                    "message": "source.git is required when source_type == 'git'",
                }
            )

        # 4. Sections line range bounds
        total_lines = max(1, len(md_text.splitlines()))
        for sec in meta.get("sections") or []:
            s_line = sec.get("start_line", 0)
            e_line = sec.get("end_line", 0)
            if s_line < 1 or e_line < s_line or e_line > total_lines:
                violations.append(
                    {
                        "doc_id": did,
                        "rule": "section_line_bounds",
                        "message": f"Section '{sec.get('heading')}' lines {s_line}-{e_line} out of bounds (1-{total_lines})",
                    }
                )

        # 5. Broken relations check
        for rel in meta.get("relations") or []:
            target_id = rel.get("target_doc_id")
            if target_id and target_id not in existing_doc_ids:
                violations.append(
                    {
                        "doc_id": did,
                        "rule": "broken_relation",
                        "message": f"Relation target_doc_id '{target_id}' does not exist",
                    }
                )

        # 6. Unredacted secret leak check (doc.md body and every tag/entity array)
        findings = detect_unredacted_secrets(md_text)
        for f in findings:
            violations.append(
                {
                    "doc_id": did,
                    "rule": "redaction_leak",
                    "message": f"Unredacted {f.rule_type} detected at line {f.line_no}",
                }
            )
        for field, values in _tag_arrays(meta).items():
            for value in values:
                if detect_unredacted_secrets(str(value)):
                    violations.append(
                        {
                            "doc_id": did,
                            "rule": "redaction_leak",
                            "message": f"Unredacted secret detected in {field}: '{value}'",
                        }
                    )

    report = {
        "generated_at": utc_now_iso(),
        "strict": strict,
        "checked_docs": checked_count,
        "passed": len(violations) == 0,
        "violation_count": len(violations),
        "violations": violations,
    }
    report_path = root / "reports" / "validation-report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if violations:
        raise KBError(
            code="VALIDATION_FAILED",
            message=f"Validation failed with {len(violations)} violation(s). See reports/validation-report.json.",
            exit_code=EXIT_VALIDATION_FAILED,
            details=report,
        )
    return report
