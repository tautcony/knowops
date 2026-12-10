"""Metadata extraction, curated preservation, and human-lock .proposed isolation."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from kb_cli import __version__
from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import doc_dir, find_doc_dir, sha256_text, staging_dir, utc_now_iso
from kb_cli.core.io_utils import atomic_write_json, atomic_write_text
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state
from kb_cli.core.pipeline.validate import validate_docs
from kb_cli.core.tags import (
    derive_rule_tags,
    excluded_tag_set,
    normalize_llm_tags,
    normalize_tags,
    scenario_defaults,
)


def _slugify_anchor(heading: str, fallback_line: int) -> str:
    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", heading.strip().lower()).strip("-")
    if not slug:
        return f"#section-{fallback_line}"
    return f"#{slug}"


def extract_sections(md_text: str) -> list[dict[str, Any]]:
    """Extract ## / ### sections with accurate 1-based start_line and end_line."""
    lines = md_text.splitlines()
    total_lines = max(1, len(lines))
    headings: list[tuple[int, str, str]] = []
    in_fence = False

    for idx, line in enumerate(lines, start=1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+)$", line)
        if m:
            level = len(m.group(1))
            if level >= 2:
                title = m.group(2).strip()
                headings.append((idx, title, _slugify_anchor(title, idx)))

    if not headings:
        # Fallback to H1 or full document
        first_title = "Document"
        for line in lines:
            m = re.match(r"^#\s+(.+)$", line)
            if m:
                first_title = m.group(1).strip()
                break
        return [
            {
                "heading": first_title,
                "anchor": _slugify_anchor(first_title, 1),
                "start_line": 1,
                "end_line": total_lines,
            }
        ]

    sections: list[dict[str, Any]] = []
    seen_anchors: dict[str, int] = {}
    for i, (start_line, heading, anchor) in enumerate(headings):
        end_line = headings[i + 1][0] - 1 if i + 1 < len(headings) else total_lines
        if end_line < start_line:
            end_line = start_line
        count = seen_anchors.get(anchor, 0) + 1
        seen_anchors[anchor] = count
        unique_anchor = anchor if count == 1 else f"{anchor}-{count}"
        sections.append(
            {
                "heading": heading,
                "anchor": unique_anchor,
                "start_line": start_line,
                "end_line": end_line,
            }
        )
    return sections


def compute_body_hash(md_text: str) -> str:
    """Compute normalized LF SHA-256 hash of a Markdown body for conflict baseline tracking."""
    return sha256_text(md_text.replace("\r\n", "\n").replace("\r", "\n"))


def has_human_body_divergence(meta: dict[str, Any], md_text: str | None) -> bool:
    """Return True if doc.md diverged from machine_body_hash (with one-time legacy lock_human_edits fallback)."""
    gov = meta.get("governance") or {}
    machine_hash = gov.get("machine_body_hash")
    if machine_hash:
        if md_text is None:
            return False
        return compute_body_hash(md_text) != str(machine_hash)
    return bool(gov.get("lock_human_edits", False))


def _build_meta_dict(
    root: Path,
    payload: dict[str, Any],
    md_text: str,
    existing_meta: dict[str, Any] | None,
    taxonomy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pr = payload["parse_result"]
    sections = extract_sections(md_text)
    source_type = payload["source_type"]
    taxonomy = taxonomy or {}
    default_tags = scenario_defaults(
        taxonomy, payload.get("category", ""), payload.get("scenario", "")
    )
    rule_tags = derive_rule_tags(
        title=pr.get("title") or "",
        summary=pr.get("summary") or "",
        text=md_text,
        entities=pr.get("entities") or [],
        taxonomy=taxonomy,
    )
    excluded = excluded_tag_set(existing_meta, taxonomy)
    tags = [
        t
        for t in normalize_tags([*default_tags, *(pr.get("tags") or []), *rule_tags], taxonomy)
        if t.lower() not in excluded
    ]

    git_obj: dict[str, Any] | None = None
    if source_type == "git":
        registry_url = payload.get("repo_url") or ""
        # Try to keep existing repo_url if available
        if not registry_url and existing_meta:
            git_obj_old = (existing_meta.get("source") or {}).get("git")
            if isinstance(git_obj_old, dict):
                registry_url = git_obj_old.get("repo_url", "")
        from kb_cli.core.paths import default_git_rel_path

        git_obj = {
            "repo_url": registry_url or default_git_rel_path(root, payload["source_id"]),
            "branch": payload.get("branch") or "main",
            "commit_sha": payload.get("commit_sha") or "0000000",
            "file_path": payload["rel_path"],
            "commit_time": payload.get("commit_time"),
        }

    source_block: dict[str, Any] = {
        "source_id": payload["source_id"],
        "source_key": payload["source_key"],
        "source_type": source_type,
        "standard_source": payload.get("standard_source"),
        "source_section": payload.get("source_section"),
        "git": git_obj,
        "raw_path": payload["raw_path"],
        "content_hash": payload["content_hash"],
        "ingested_at": payload["ingested_at"],
        "pipeline_version": payload.get("pipeline_version") or __version__,
    }

    old_gov = (existing_meta or {}).get("governance") or {}
    old_status = old_gov.get("status", "draft")
    if old_status == "deprecated" and payload.get("reactivate"):
        old_status = "draft"
    old_rev = int(old_gov.get("revision", 0))
    old_owner = old_gov.get("owner") or payload.get("owner")
    body_hash = compute_body_hash(md_text)

    meta: dict[str, Any] = {
        "schema_version": "1.1",
        "doc_id": payload["doc_id"],
        "title": pr["title"],
        "category": payload["category"],
        "scenario": payload["scenario"],
        "summary": pr["summary"],
        "tags": tags,
        "entities": pr.get("entities") or [],
        "relations": (existing_meta or {}).get("relations") or [],
        "sections": sections,
        "source": source_block,
        "governance": {
            "owner": old_owner,
            "status": old_status,
            "revision": max(1, old_rev),
            "update_state": old_gov.get("update_state", "synced"),
            "confidence": old_gov.get("confidence", 1.0),
            "issues": old_gov.get("issues", []),
            "machine_body_hash": body_hash,
        },
    }

    # Preserve curated and extraction blocks intact
    if existing_meta and "curated" in existing_meta:
        meta["curated"] = existing_meta["curated"]
    if existing_meta and "extraction" in existing_meta:
        meta["extraction"] = existing_meta["extraction"]
    # LLM tags belong to the extraction pipeline; meta refreshes never drop them.
    if existing_meta:
        merged_llm = normalize_llm_tags(existing_meta, taxonomy)
        if merged_llm:
            meta["llm_tags"] = merged_llm

    return meta


def strip_deprecated_meta_fields(root: Path) -> int:
    """Migrate deprecated legacy fields (``tag_type``, ``llm_tag_details``, bare ``llm_tags``) in doc metadata."""
    from kb_cli.core.paths import docs_dir

    docs_root = docs_dir(root)
    if not docs_root.is_dir():
        return 0
    taxonomy: dict[str, Any] | None = None
    cleaned = 0
    for meta_path in docs_root.glob("*/*/*/doc.meta*.json"):
        try:
            raw = meta_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if '"tag_type"' not in raw and '"llm_tag_details"' not in raw and '"llm_tags"' not in raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        changed = False
        if "tag_type" in data:
            data.pop("tag_type", None)
            changed = True
        raw_llm = data.get("llm_tags")
        has_bare_llm = isinstance(raw_llm, list) and any(not isinstance(item, dict) for item in raw_llm)
        if "llm_tag_details" in data or has_bare_llm:
            if taxonomy is None:
                taxonomy = load_taxonomy(root)
            data["llm_tags"] = normalize_llm_tags(data, taxonomy)
            data.pop("llm_tag_details", None)
            changed = True
        if changed:
            atomic_write_text(meta_path, json.dumps(data, ensure_ascii=False, indent=2))
            cleaned += 1
    return cleaned


def apply_meta_items(
    root: Path,
    *,
    changed: bool = True,
    doc_id: str | None = None,
    mark_committing: bool = False,
    force: bool = False,
    doc_ids: set[str] | None = None,
    staging_root: Path | None = None,
    validate: bool = False,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Prepare document pairs and optionally validate them before writing to the knowledge base."""
    default_staging_root = staging_dir(root, "")
    staging_root = staging_root or default_staging_root
    if state is None:
        state = load_sync_state(root)
    taxonomy = load_taxonomy(root)
    updated_docs: list[str] = []
    proposed_docs: list[str] = []
    result: dict[str, Any] = {"updated": updated_docs, "proposed": proposed_docs}

    if doc_ids is None and staging_root == default_staging_root:
        failed_ids: set[str] = set()
        for src_state in state["sources"].values():
            for frec in (src_state.get("files") or {}).values():
                units = frec.get("units") or {}
                if units:
                    for urec in units.values():
                        if urec.get("status") == "failed" and urec.get("doc_id"):
                            failed_ids.add(urec["doc_id"])
                elif frec.get("status") == "failed" and frec.get("doc_id"):
                    failed_ids.add(frec["doc_id"])
    else:
        failed_ids = set()

    if doc_id and doc_id not in failed_ids and not (staging_root / doc_id / "ingested.json").is_file():
        ddir = find_doc_dir(root, doc_id)
        if ddir and (ddir / "doc.md").is_file() and (ddir / "doc.meta.json").is_file():
            md_text = (ddir / "doc.md").read_text(encoding="utf-8")
            meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
            meta["sections"] = extract_sections(md_text)
            if validate:
                result["validation"] = validate_docs(root, doc_id=doc_id, strict=True, candidates={doc_id: (meta, md_text)})
            atomic_write_text(ddir / "doc.meta.json", json.dumps(meta, ensure_ascii=False, indent=2))
            updated_docs.append(doc_id)
            return result

    target_ids = doc_ids
    if doc_id:
        target_ids = {doc_id}
    elif changed and doc_ids is None:
        target_ids = set()
        for src_state in state["sources"].values():
            for frec in (src_state.get("files") or {}).values():
                units = frec.get("units") or {}
                if units:
                    for urec in units.values():
                        if urec.get("status") in ("pending", "committing") and urec.get("doc_id"):
                            target_ids.add(urec["doc_id"])
                elif frec.get("status") in ("pending", "committing") and frec.get("doc_id"):
                    target_ids.add(frec["doc_id"])

    prepared: list[tuple[Path, Path, dict[str, Any], str, dict[str, Any] | None]] = []
    staged_dirs = sorted(staging_root.iterdir()) if staging_root.is_dir() else []
    for sdir in staged_dirs:
        did = sdir.name
        if did in failed_ids or (target_ids is not None and did not in target_ids):
            continue
        ingested_file = sdir / "ingested.json"
        norm_file = sdir / "normalized.md"
        if not ingested_file.is_file() or not norm_file.is_file():
            continue

        payload = json.loads(ingested_file.read_text(encoding="utf-8"))
        md_text = norm_file.read_text(encoding="utf-8")
        ddir = doc_dir(root, payload["category"], payload["scenario"], did)
        meta_path = ddir / "doc.meta.json"
        md_path = ddir / "doc.md"
        existing_meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else None
        new_meta = _build_meta_dict(root, payload, md_text, existing_meta, taxonomy)
        locked_meta = None

        if existing_meta is not None:
            existing_md = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
            old_source = existing_meta.get("source") or {}
            old_gov = existing_meta["governance"]
            content_changed = old_source.get("content_hash") != payload["content_hash"] or existing_md != md_text
            source_moved = old_source.get("source_key") != new_meta["source"].get("source_key")
            pver_changed = old_source.get("pipeline_version") != new_meta["source"].get("pipeline_version")
            status_changed = old_gov.get("status") != new_meta["governance"]["status"]
            if content_changed or source_moved or pver_changed or status_changed:
                new_meta["governance"]["revision"] = int(old_gov.get("revision", 1)) + 1
            if content_changed and old_gov.get("status") in ("reviewed", "published"):
                new_meta["governance"]["update_state"] = "needs_review"
            if has_human_body_divergence(existing_meta, existing_md) and not force and (content_changed or source_moved):
                locked_meta = existing_meta

        prepared.append((sdir, ddir, new_meta, md_text, locked_meta))

    if validate:
        if doc_ids is None and doc_id is None:
            strip_deprecated_meta_fields(root)
        result["validation"] = validate_docs(
            root,
            doc_id=doc_id,
            strict=True,
            candidates={ddir.name: (meta, md) for _, ddir, meta, md, _ in prepared},
        )

    pending_replace: list[tuple[Path, Path, Path, Path, Path, Path]] = []
    committed_ids: set[str] = set()
    for sdir, ddir, new_meta, md_text, locked_meta in prepared:
        did = ddir.name
        ddir.mkdir(parents=True, exist_ok=True)
        meta_path = ddir / "doc.meta.json"
        md_path = ddir / "doc.md"
        if locked_meta is not None:
            locked_meta.pop("tag_type", None)
            atomic_write_text(ddir / "doc.md.proposed", md_text)
            atomic_write_text(ddir / "doc.meta.proposed.json", json.dumps(new_meta, ensure_ascii=False, indent=2))
            locked_meta["governance"]["revision"] = new_meta["governance"]["revision"]
            atomic_write_text(meta_path, json.dumps(locked_meta, ensure_ascii=False, indent=2))
            proposed_docs.append(did)
            continue

        meta_tmp = ddir / "doc.meta.json.tmp"
        md_tmp = ddir / "doc.md.tmp"
        meta_tmp.write_text(json.dumps(new_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        md_tmp.write_text(md_text, encoding="utf-8")
        pending_replace.append((sdir, ddir, meta_tmp, meta_path, md_tmp, md_path))
        committed_ids.add(did)

    if mark_committing and committed_ids:
        now = utc_now_iso()
        for src_state in state["sources"].values():
            for frec in (src_state.get("files") or {}).values():
                for urec in (frec.get("units") or {}).values():
                    if urec.get("doc_id") in committed_ids:
                        urec["status"] = "committing"
                        urec["updated_at"] = now
                if frec.get("doc_id") in committed_ids:
                    frec["status"] = "committing"
                    frec["updated_at"] = now
        save_sync_state(root, state)

    for sdir, ddir, meta_tmp, meta_path, md_tmp, md_path in pending_replace:
        did = ddir.name
        os.replace(meta_tmp, meta_path)
        os.replace(md_tmp, md_path)

        staged_assets = sdir / "assets"
        if staged_assets.is_dir():
            target_assets = ddir / "assets"
            target_assets.mkdir(parents=True, exist_ok=True)
            for af in staged_assets.iterdir():
                if af.is_file():
                    shutil.copy2(af, target_assets / af.name)

        if staging_root != default_staging_root:
            shutil.copytree(sdir, default_staging_root / did, dirs_exist_ok=True)
        updated_docs.append(did)

    return result
