"""Read-only quality gate validation against meta.schema.json, taxonomy.yaml, relations, sections, and secrets."""

from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any

import jsonschema

from kb_cli.core.config import load_meta_schema, load_taxonomy, resolve_index_db_url, validate_workspace_config
from kb_cli.core.db import is_sqlite_url
from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_VALIDATION_FAILED, KBError
from kb_cli.core.redact import detect_unredacted_secrets
from kb_cli.core.tags import normalize_llm_tags


_VALIDATOR_LOCK = threading.Lock()
_VALIDATOR_CACHE: dict[str, Any] = {}


def _get_meta_validator(schema: dict[str, Any]) -> Any:
    key = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    with _VALIDATOR_LOCK:
        validator = _VALIDATOR_CACHE.get(key)
        if validator is None:
            cls = jsonschema.validators.validator_for(schema)
            cls.check_schema(schema)
            validator = cls(schema)
            _VALIDATOR_CACHE[key] = validator
        return validator


def _collect_all_doc_dirs(root: Path, doc_id: str | None = None) -> list[Path]:
    from kb_cli.core.paths import docs_dir

    docs_root = docs_dir(root)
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
        "llm_tags": [str(d.get("tag")) for d in normalize_llm_tags(meta) if d.get("tag")],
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
    validator = _get_meta_validator(schema)
    taxonomy = load_taxonomy(root)
    categories_map = taxonomy.get("categories") or {}

    candidates = candidates or {}
    directories: dict[str, Path] | None = None
    existing_doc_ids_cache: set[str] | None = None

    def _get_directories() -> dict[str, Path]:
        nonlocal directories
        if directories is None:
            directories = {d.name: d for d in _collect_all_doc_dirs(root)}
            if doc_id and (directory := find_doc_dir(root, doc_id)):
                directories[doc_id] = directory
        return directories

    def _get_existing_doc_ids() -> set[str]:
        nonlocal existing_doc_ids_cache
        if existing_doc_ids_cache is None:
            existing_doc_ids_cache = set(_get_directories().keys()) | set(candidates.keys())
        return existing_doc_ids_cache

    if doc_id:
        target_ids = [doc_id] if (doc_id in candidates or doc_id in _get_existing_doc_ids()) else []
    elif candidates:
        target_ids = sorted(candidates.keys())
    else:
        target_ids = sorted(_get_existing_doc_ids())

    violations: list[dict[str, Any]] = []
    checked_count = 0

    for did in target_ids:
        checked_count += 1
        if did in candidates:
            meta, md_text = candidates[did]
        else:
            ddir = _get_directories()[did]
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
            validator.validate(meta)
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
        relations = meta.get("relations") or []
        if relations:
            existing_doc_ids = _get_existing_doc_ids()
            for rel in relations:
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
        "config_diagnostics": validate_workspace_config(root),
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


def get_validation_report(root: Path, *, refresh: bool = False) -> dict[str, Any]:
    """Aggregate validation report, pending merges, needs_review, and deprecated docs."""
    from kb_cli.core.db import index_db_file, open_index_db
    from kb_cli.core.extraction.queue import open_jobs_db, row_to_job

    rep_path = root / "reports" / "validation-report.json"
    if refresh or not rep_path.is_file():
        try:
            validation = validate_docs(root, strict=False)
        except KBError as exc:
            if exc.code == "VALIDATION_FAILED":
                validation = exc.details or {"passed": False, "violations": [], "violation_count": 0}
            else:
                raise
    else:
        validation = json.loads(rep_path.read_text(encoding="utf-8"))

    pending_merge: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    deprecated: list[dict[str, Any]] = []

    if index_db_file(root).is_file() or not is_sqlite_url(resolve_index_db_url(root)):
        try:
            from sqlalchemy import or_, select
            from kb_cli.core.models.index import DocsMeta

            session, _ = open_index_db(root, read_only=True)
            try:
                for row in session.execute(
                    select(
                        DocsMeta.doc_id,
                        DocsMeta.title,
                        DocsMeta.category,
                        DocsMeta.scenario,
                        DocsMeta.revision,
                        DocsMeta.status,
                        DocsMeta.update_state,
                        DocsMeta.updated_at,
                    )
                    .where(or_(DocsMeta.update_state == "needs_review", DocsMeta.status == "deprecated"))
                    .order_by(DocsMeta.doc_id)
                ).mappings().all():
                    entry = {
                        "doc_id": row["doc_id"],
                        "title": row["title"] or row["doc_id"],
                        "category": row["category"],
                        "scenario": row["scenario"],
                        "revision": row["revision"] or 1,
                        "status": row["status"],
                        "update_state": row["update_state"],
                        "updated_at": row["updated_at"],
                    }
                    if row["update_state"] == "needs_review":
                        needs_review.append(entry)
                    if row["status"] == "deprecated":
                        deprecated.append(entry)
            finally:
                session.close()
        except KBError:
            pass

    from kb_cli.core.paths import docs_dir

    docs_root = docs_dir(root)
    if docs_root.is_dir():
        proposed_dirs = sorted(
            {
                p.parent
                for pattern in ("*/*/*/doc.md.proposed", "*/*/*/doc.meta.proposed.json")
                for p in docs_root.glob(pattern)
            }
        )
        for ddir in proposed_dirs:
            meta_file = ddir / "doc.meta.json"
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
            except (ValueError, OSError):
                meta = {}
            did = meta.get("doc_id", ddir.name)
            gov = meta.get("governance") or {}
            pending_merge.append(
                {
                    "doc_id": did,
                    "title": meta.get("title", did),
                    "category": meta.get("category"),
                    "scenario": meta.get("scenario"),
                    "revision": gov.get("revision", 1),
                    "status": gov.get("status"),
                    "update_state": gov.get("update_state"),
                    "updated_at": gov.get("updated_at"),
                    "merge_kind": "upstream_proposed",
                    "job_id": None,
                }
            )

    jobs_session = open_jobs_db(root)
    try:
        from sqlalchemy import select
        from kb_cli.core.models.jobs import ExtractionJob

        rows = (
            jobs_session.execute(
                select(ExtractionJob)
                .where(ExtractionJob.status == "pending_merge")
                .order_by(ExtractionJob.submitted_at.desc())
            )
            .scalars()
            .all()
        )
        for r in rows:
            pending_merge.append(
                {
                    "doc_id": r.doc_id,
                    "title": r.doc_id,
                    "revision": r.base_revision,
                    "merge_kind": "extraction_candidate",
                    "job_id": r.job_id,
                    "profile_id": r.profile_id,
                    "updated_at": row_to_job(r)["created_at"],
                }
            )
    finally:
        jobs_session.close()

    return {
        "validation": validation,
        "pending_merge": pending_merge,
        "needs_review": needs_review,
        "deprecated": deprecated,
    }
