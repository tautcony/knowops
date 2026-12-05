"""Publish validated extraction candidates under the workspace lock."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.extraction.queue import cancel_job, defer_job_index_refresh, finish_job_status, get_job_status, record_job_event
from kb_cli.core.extraction.references import cited_references, reference_dependency_problems
from kb_cli.core.extraction.state import (
    ENH_END,
    ENH_START,
    compute_base_fingerprint,
    compute_extraction_output_hash,
    strip_extraction_section,
)
from kb_cli.core.extraction.tagging import apply_suggested_tags
from kb_cli.core.extraction.validator import (
    VALID_RELATION_TYPES,
    assert_valid_candidate,
    load_snapshot_inputs,
    render_extraction_section,
)
from kb_cli.core.pipeline.meta import extract_sections
from kb_cli.core.redact import detect_unredacted_secrets
from kb_cli.core.search.index import run_index


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _apply_suggested_relations(
    root: Path,
    doc_id: str,
    meta: dict[str, Any],
    candidate: dict[str, Any],
) -> int:
    """Materialize LLM-suggested document relations into `meta['relations']` with `status='draft'`."""
    suggestions = candidate.get("suggested_relations")
    if not isinstance(suggestions, list) or not suggestions:
        return 0
    existing_rels = list(meta.get("relations") or [])
    existing_pairs = {
        (str(r.get("type") or ""), str(r.get("target_doc_id") or ""))
        for r in existing_rels
        if r.get("target_doc_id")
    }
    existing_targets = {str(r.get("target_doc_id") or "") for r in existing_rels if r.get("target_doc_id")}
    added = 0
    for entry in suggestions:
        if not isinstance(entry, dict):
            continue
        rel_type = str(entry.get("type") or "").strip()
        target_id = str(entry.get("target_doc_id") or "").strip()
        if not target_id or target_id == doc_id or rel_type not in VALID_RELATION_TYPES:
            continue
        if (rel_type, target_id) in existing_pairs or target_id in existing_targets:
            continue
        if not find_doc_dir(root, target_id):
            continue
        rel: dict[str, Any] = {
            "type": rel_type,
            "target_doc_id": target_id,
            "status": "draft",
        }
        note = str(entry.get("note") or "").strip()
        if note:
            rel["note"] = note
        existing_rels.append(rel)
        existing_pairs.add((rel_type, target_id))
        existing_targets.add(target_id)
        added += 1
    if added:
        meta["relations"] = existing_rels
    return added


def _finish_publication(root: Path, doc_id: str, job_id: str, revision: int) -> dict[str, Any]:
    result = {"doc_id": doc_id, "job_id": job_id, "revision": revision}
    try:
        run_index(root, doc_id=doc_id, rebuild=False)
    except Exception as exc:
        defer_job_index_refresh(root, job_id, str(exc))
        return {**result, "status": "queued", "phase": "index"}
    finish_job_status(root, job_id=job_id, status="succeeded")
    record_job_event(
        root, job_id, phase="done", event_type="succeeded",
        message=f"Applied extraction to {doc_id} (revision={revision}).",
    )
    return {**result, "status": "succeeded"}


def recover_published_extraction(root: Path, job: dict[str, Any]) -> dict[str, Any] | None:
    """Finish the index phase of a claimed job under the workspace lock."""
    ddir = find_doc_dir(root, job["doc_id"])
    if ddir is None or not (ddir / "doc.meta.json").is_file():
        if job["phase"] == "index":
            finish_job_status(root, job_id=job["job_id"], status="superseded", error_code="DOC_NOT_FOUND")
            return {"job_id": job["job_id"], "doc_id": job["doc_id"], "status": "superseded"}
        return None
    meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    last = (meta.get("extraction") or {}).get("last_applied") or {}
    if last.get("job_id") != job["job_id"]:
        if job["phase"] == "index":
            finish_job_status(root, job_id=job["job_id"], status="superseded", error_code="VERSION_CONFLICT")
            return {"job_id": job["job_id"], "doc_id": job["doc_id"], "status": "superseded"}
        return None
    return _finish_publication(root, job["doc_id"], job["job_id"], int(last["base_revision"]))


def apply_validated_candidate(
    root: Path,
    *,
    doc_id: str,
    job: dict[str, Any],
    candidate: dict[str, Any],
    expected_revision: int | None = None,
    respect_lock: bool = True,
    markdown: str | None = None,
) -> dict[str, Any]:
    """Verify base_fingerprint & lock status under workspace_lock, then render and commit doc.md + meta + index."""
    ddir = find_doc_dir(root, doc_id)
    if not ddir or not (ddir / "doc.meta.json").is_file() or not (ddir / "doc.md").is_file():
        finish_job_status(
            root,
            job_id=job["job_id"],
            status="superseded",
            error_code="DOC_NOT_FOUND",
            error_message=f"Document '{doc_id}' no longer exists.",
        )
        return {"status": "superseded", "reason": "doc_not_found"}

    meta_path = ddir / "doc.meta.json"
    md_path = ddir / "doc.md"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    cur_md = md_path.read_text(encoding="utf-8")
    base_md, _ = strip_extraction_section(cur_md)

    cur_rev = int((meta.get("governance") or {}).get("revision", 1))
    if expected_revision is not None and cur_rev != expected_revision:
        raise KBError(
            code="REVISION_MISMATCH",
            message=f"Expected revision {expected_revision}, but current revision is {cur_rev}.",
            exit_code=EXIT_MERGE_CONFLICT,
            details={"doc_id": doc_id, "current_revision": cur_rev},
        )
    previous = (meta.get("extraction") or {}).get("last_applied") or {}
    if previous.get("job_id") == job["job_id"]:
        return _finish_publication(root, doc_id, job["job_id"], int(previous["base_revision"]))

    cur_fp = compute_base_fingerprint(
        category=str(meta.get("category") or ""),
        scenario=str(meta.get("scenario") or ""),
        source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
        base_md=base_md,
    )
    if cur_fp != job["base_fingerprint"]:
        finish_job_status(
            root,
            job_id=job["job_id"],
            status="superseded",
            error_code="VERSION_CONFLICT",
            error_message="Base document changed while extraction job was in flight.",
        )
        record_job_event(
            root,
            job["job_id"],
            phase="publish",
            event_type="superseded",
            message="Base document fingerprint changed; marked superseded.",
        )
        return {"status": "superseded", "reason": "base_fingerprint_mismatch"}

    has_upstream_proposed = (ddir / "doc.md.proposed").is_file() or (ddir / "doc.meta.proposed.json").is_file()
    is_locked = bool((meta.get("governance") or {}).get("lock_human_edits"))

    cited = cited_references(root, Path(str(job["snapshot_dir"])), candidate)
    reference_problems = reference_dependency_problems(root, cited)
    if reference_problems:
        affected = sorted({str(item["doc_id"]) for item in reference_problems})
        finish_job_status(
            root,
            job_id=job["job_id"],
            status="superseded",
            error_code="REFERENCE_VERSION_CONFLICT",
            error_message=f"Cited reference document(s) changed or unavailable: {', '.join(affected)}.",
        )
        record_job_event(
            root,
            job["job_id"],
            phase="publish",
            event_type="superseded",
            message=f"Cited reference version changed; marked superseded ({', '.join(affected)}).",
            payload={"references": reference_problems},
        )
        return {
            "status": "superseded", "reason": "reference_version_mismatch",
            "references": affected, "reference_problems": reference_problems,
        }

    if respect_lock and (is_locked or has_upstream_proposed):
        sdir = Path(job["snapshot_dir"])
        (sdir / "candidate.validated.json").write_text(
            json.dumps(candidate, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        finish_job_status(root, job_id=job["job_id"], status="pending_merge", phase="publish")
        record_job_event(
            root,
            job["job_id"],
            phase="publish",
            event_type="pending_merge",
            message="Document is human-locked or has pending .proposed; awaiting kb-cli merge --job.",
        )
        return {"status": "pending_merge", "doc_id": doc_id, "job_id": job["job_id"]}

    if has_upstream_proposed:
        raise KBError(
            code="UPSTREAM_PROPOSED_PENDING",
            message=f"Document '{doc_id}' has unresolved .proposed changes; resolve them before merging extraction job.",
            exit_code=EXIT_MERGE_CONFLICT,
        )

    enh_block = markdown if markdown is not None else render_extraction_section(
        candidate,
        job_id=job["job_id"],
        profile_id=job["profile_id"],
        profile_version=job["profile_version"],
        doc_id=doc_id,
        base_fingerprint=cur_fp,
    )
    extraction_md = f"{enh_block.rstrip()}\n"
    out_hash = compute_extraction_output_hash(extraction_md)

    profile_json_path = Path(job["snapshot_dir"]) / "profile.json"
    agent_name = "pi"
    if profile_json_path.is_file():
        agent_name = str(json.loads(profile_json_path.read_text(encoding="utf-8")).get("agent") or "pi")

    applied_at = utc_now_iso()
    extraction_json_payload = {
        "schema_version": str(candidate.get("schema_version") or "1.0"),
        "doc_id": doc_id,
        "job_id": job["job_id"],
        "profile_id": job["profile_id"],
        "profile_version": job["profile_version"],
        "agent": agent_name,
        "base_fingerprint": cur_fp,
        "base_revision": cur_rev + 1,
        "applied_at": applied_at,
        "items": candidate.get("items") or [],
    }

    meta["sections"] = extract_sections(base_md)
    meta["governance"]["revision"] = cur_rev + 1
    if meta["governance"].get("status") == "published":
        meta["governance"]["update_state"] = "needs_review"

    apply_suggested_tags(meta, candidate, load_taxonomy(root))
    _apply_suggested_relations(root, doc_id, meta, candidate)

    prev_fp = previous.get("base_fingerprint")
    cascade_depth = 1 if prev_fp and prev_fp == cur_fp else 0

    meta.setdefault("extraction", {})["last_applied"] = {
        "job_id": job["job_id"],
        "profile_id": job["profile_id"],
        "profile": job["profile_id"],
        "profile_version": job["profile_version"],
        "agent": agent_name,
        "base_fingerprint": cur_fp,
        "base_content_hash": (meta.get("source") or {}).get("content_hash"),
        "base_revision": cur_rev + 1,
        "output_hash": out_hash,
        "cascade_depth": cascade_depth,
        "applied_at": applied_at,
    }
    meta["extraction"]["last_applied"]["references"] = cited

    if base_md != cur_md:
        _atomic_write_text(md_path, base_md)
    _atomic_write_text(ddir / "extraction.md", extraction_md)
    _atomic_write_text(ddir / "extraction.json", json.dumps(extraction_json_payload, ensure_ascii=False, indent=2))
    _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))
    return _finish_publication(root, doc_id, job["job_id"], cur_rev + 1)


def _parse_extraction_markdown_items(ext_md: str, *, strict_citations: bool = False) -> list[dict[str, Any]]:
    """Parse edited extraction.md back into structured knowledge card items."""
    kind_by_heading = {
        "业务规则与约束": "fact",
        "资料冲突": "conflict",
        "待确认项": "open_question",
    }
    items: list[dict[str, Any]] = []
    current_kind = "fact"
    current_item: dict[str, Any] | None = None
    fallback_lines: list[str] = []

    for raw_line in ext_md.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped or stripped in (ENH_START, ENH_END):
            continue
        if stripped.startswith("## "):
            continue
        if stripped.startswith("> 任务 "):
            continue
        if stripped.startswith("### "):
            heading = stripped[4:].strip()
            current_kind = kind_by_heading.get(heading, current_kind)
            current_item = None
            continue

        item_match = re.match(r"^-\s+\*\*(.+?)\*\*[：:]\s*(.*)$", stripped)
        if item_match:
            current_item = {
                "kind": current_kind,
                "title": item_match.group(1).strip(),
                "content": item_match.group(2).strip(),
                "evidences": [],
            }
            items.append(current_item)
            continue

        ev_match = re.match(
            r'^\s+-\s*依据[：:]\s*`?([^`\s]+)`?\s+L(\d+)-L(\d+)\s*[—\-]+\s*"(.*)"\s*$',
            line,
        )
        if ev_match and current_item is not None:
            current_item["evidences"].append(
                {
                    "input_id": ev_match.group(1),
                    "start_line": int(ev_match.group(2)),
                    "end_line": int(ev_match.group(3)),
                    "quote": ev_match.group(4),
                }
            )
            continue
        if strict_citations and re.match(r"^\s+-\s*依据[：:]", line):
            raise KBError(
                code="EXTRACTMENT_VALIDATION_FAILED",
                message="Malformed extraction citation. Include an input ID, line range and quoted text below an item.",
                exit_code=EXIT_ERROR,
            )

        if current_item is not None and not stripped.startswith("- "):
            current_item["content"] = (
                f"{current_item['content']}\n{stripped}".strip()
                if current_item["content"]
                else stripped
            )
        else:
            fallback_lines.append(stripped)

    if not items and fallback_lines:
        items.append(
            {
                "kind": "fact",
                "title": "人工合并结果",
                "content": "\n".join(fallback_lines),
                "evidences": [],
            }
        )
    return items


def merge_extraction_job(
    root: Path,
    *,
    doc_id: str,
    job_id: str,
    expected_revision: int | None = None,
    reject: bool = False,
    edited_markdown: str | None = None,
) -> dict[str, Any]:
    """Apply or reject a pending_merge extraction job via kb-cli merge <doc_id> --job <job_id>."""
    job = get_job_status(root, job_id)
    if job["doc_id"] != doc_id:
        raise KBError(
            code="JOB_DOC_MISMATCH",
            message=f"Job '{job_id}' belongs to '{job['doc_id']}', not '{doc_id}'.",
            exit_code=EXIT_ERROR,
        )
    if job["status"] not in ("pending_merge", "queued", "running"):
        raise KBError(
            code="INVALID_JOB_STATE",
            message=f"Job '{job_id}' has status '{job['status']}' and cannot be merged.",
            exit_code=EXIT_ERROR,
        )

    if reject:
        cancel_job(root, job_id, reject_candidate=True)
        return {"doc_id": doc_id, "job_id": job_id, "action": "reject_extraction", "revision": expected_revision}

    snapshot = Path(job["snapshot_dir"])
    cand_path = snapshot / "candidate.validated.json"
    markdown = edited_markdown
    if markdown is None and not cand_path.is_file():
        legacy_path = Path(job["candidate_path"]) if job.get("candidate_path") else snapshot / "candidate.md"
        if not legacy_path.is_file():
            raise KBError(
                code="CANDIDATE_NOT_FOUND",
                message=f"Validated candidate not found for job '{job_id}'.",
                exit_code=EXIT_ERROR,
            )
        markdown = legacy_path.read_text(encoding="utf-8")
    if markdown is None:
        candidate = json.loads(cand_path.read_text(encoding="utf-8"))
    else:
        _, block = strip_extraction_section(markdown)
        markdown = block or markdown
        if detect_unredacted_secrets(markdown):
            raise KBError(code="UNREDACTED_SECRET", message="Extraction contains an unredacted secret.", exit_code=EXIT_ERROR)
        candidate = {
            "schema_version": "1.0",
            "items": _parse_extraction_markdown_items(markdown, strict_citations=edited_markdown is not None),
        }
        if edited_markdown is not None:
            assert_valid_candidate(
                candidate, load_snapshot_inputs(snapshot), load_taxonomy(root), require_evidence=False,
            )
    res = apply_validated_candidate(
        root,
        doc_id=doc_id,
        job=job,
        candidate=candidate,
        expected_revision=expected_revision,
        respect_lock=False,
        markdown=markdown,
    )
    if res.get("status") == "superseded":
        if res.get("reason") == "reference_version_mismatch":
            message = (
                f"Extraction job '{job_id}' is superseded because cited reference document(s) "
                f"{', '.join(res.get('references') or [])} changed, were deprecated, or were deleted."
            )
        else:
            message = f"Extraction job '{job_id}' is superseded because base document '{doc_id}' changed."
        raise KBError(
            code="VERSION_CONFLICT",
            message=message,
            exit_code=EXIT_MERGE_CONFLICT,
            details=res,
        )
    return {"doc_id": doc_id, "job_id": job_id, "action": "merge_extraction", **res}
