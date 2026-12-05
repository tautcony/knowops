"""Ingest stage: parser dispatch, pre-persistence redaction, multi-unit splitting, and CodeGraph extraction."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from kb_cli import __version__
from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import (
    compute_pipeline_version,
    find_doc_dir,
    is_supported_extension,
    make_doc_id,
    resolve_parser_name,
    staging_dir,
    utc_now_iso,
)
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state
from kb_cli.core.pipeline.sync import apply_pending_deprecation, mark_source_item_deleted
from kb_cli.parsers import ensure_builtin_parsers_registered
from kb_cli.parsers.base import clamp_summary, require_parser
from kb_cli.parsers.models import ParsedUnit, ParserContext


def _dispatch_units(
    *,
    root: Path,
    raw_path: Path,
    category: str,
    scenario: str,
    doc_id: str,
    source_id: str,
    source_type: str,
    source_key: str,
    commit_sha: str,
    rel_path: str,
    taxonomy: dict[str, Any],
) -> tuple[list[ParsedUnit], str, int]:
    """Parse and validate a source before staging any of its units."""
    ensure_builtin_parsers_registered()
    parser_name = resolve_parser_name(taxonomy, category, scenario, rel_path)
    parser = require_parser(parser_name)
    ctx = ParserContext(
        root=root,
        source_id=source_id,
        source_type=source_type,
        source_key=source_key,
        doc_id=doc_id,
        rel_path=rel_path,
        category=category,
        scenario=scenario,
        commit_sha=commit_sha,
    )
    units = parser.parse(raw_path, ctx)
    keys = [unit.sub_key for unit in units]
    if not units or any(
        key is not None and (not isinstance(key, str) or not key.strip() or "::" in key)
        for key in keys
    ) or (len(keys) > 1 and (None in keys or len(set(keys)) != len(keys))):
        raise KBError(
            code="INVALID_PARSED_UNITS",
            message=f"Parser '{parser_name}' must return at least one unit and unique non-empty keys for split units.",
            exit_code=EXIT_ERROR,
        )
    redactions = sum(int(unit.extra.get("redacted_count", 0)) for unit in units)
    return units, parser_name, redactions


def _preserve_unit_keys(
    root: Path, units: list[ParsedUnit], children: dict[str, dict[str, Any]],
) -> list[ParsedUnit]:
    """Reuse a child's key when a parser still identifies its source section."""
    if not children or not any(unit.source_section for unit in units):
        return units
    section_keys: dict[str, str] = {}
    for key, child in children.items():
        section = child.get("source_section")
        if section is None and (ddir := find_doc_dir(root, child["doc_id"])):
            meta_path = ddir / "doc.meta.json"
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                section = (meta.get("source") or {}).get("source_section")
        if section:
            section_keys[section] = key.rsplit("::", 1)[1]
    if len({unit.source_section for unit in units}) != len(units):
        return units
    return [
        replace(unit, sub_key=section_keys.get(unit.source_section, unit.sub_key))
        if unit.source_section else unit
        for unit in units
    ]


def _write_staged_unit(
    staging_root: Path,
    *,
    doc_id: str,
    source_id: str,
    source_type: str,
    source_key: str,
    raw_path: Path,
    rel_path: str,
    category: str,
    scenario: str,
    owner: str | None,
    standard_source: str | None,
    commit_sha: str | None,
    commit_time: str | None,
    repo_url: str | None,
    branch: str | None,
    content_hash: str,
    pipeline_version: str,
    parser_name: str,
    redacted_count: int,
    unit: ParsedUnit,
    reactivate: bool = False,
) -> None:
    sdir = staging_root / doc_id
    sdir.mkdir(parents=True, exist_ok=True)
    if unit.assets:
        adir = sdir / "assets"
        adir.mkdir(parents=True, exist_ok=True)
        for asset_name, asset_bytes in unit.assets:
            (adir / asset_name).write_bytes(asset_bytes)

    payload = {
        "doc_id": doc_id,
        "source_id": source_id,
        "source_type": source_type,
        "source_key": source_key,
        "source_section": unit.source_section or unit.sub_key,
        "raw_path": str(raw_path),
        "rel_path": rel_path,
        "category": category,
        "scenario": scenario,
        "owner": owner,
        "standard_source": standard_source,
        "commit_sha": commit_sha,
        "commit_time": commit_time,
        "repo_url": repo_url,
        "branch": branch,
        "content_hash": content_hash,
        "pipeline_version": pipeline_version,
        "parser_name": parser_name,
        "redacted_count": redacted_count,
        "redacted_text": unit.markdown_body,
        "body_format": unit.body_format,
        "reactivate": reactivate,
        "has_assets": bool(unit.assets),
        "parse_result": {
            "title": unit.title,
            "summary": clamp_summary(unit.summary),
            "tags": unit.tags,
            "entities": unit.entities,
            "symbols": [asdict(s) for s in unit.symbols],
            "edges": [asdict(e) for e in unit.edges],
        },
        "ingested_at": utc_now_iso(),
    }
    (sdir / "ingested.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _parse_doc_type(doc_type: str | None, taxonomy: dict[str, Any]) -> tuple[str, str]:
    if not doc_type:
        return "other", "config_files"
    if "/" not in doc_type:
        raise KBError(
            code="INVALID_TAXONOMY_TYPE",
            message=f"Invalid --type '{doc_type}'. Expected '<category>/<scenario>'.",
            exit_code=EXIT_ERROR,
        )
    cat, scn = (part.strip() for part in doc_type.split("/", 1))
    cats = taxonomy.get("categories") or {}
    if cat not in cats or scn not in ((cats[cat] or {}).get("scenarios") or {}):
        raise KBError(
            code="INVALID_TAXONOMY_TYPE",
            message=f"Unknown category/scenario '{cat}/{scn}' in rules/taxonomy.yaml.",
            exit_code=EXIT_ERROR,
        )
    return cat, scn


def ingest_items(
    root: Path,
    *,
    changed: bool = True,
    doc_id: str | None = None,
    path: Path | None = None,
    doc_type: str | None = None,
    source_id: str | None = None,
    source_keys: set[str] | None = None,
    staging_root: Path | None = None,
    defer_deprecation: bool = False,
    save_state: bool = True,
    source_item_updates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Ingest queued items (or a specific doc/file) into kb/sources/staging/ with redaction."""
    taxonomy = load_taxonomy(root)
    staging_root = staging_root or staging_dir(root, "")
    if path is not None:
        raw_path = path if path.is_absolute() else (root / path)
        if not raw_path.is_file():
            raise KBError(code="FILE_NOT_FOUND", message=f"File not found: {raw_path}", exit_code=EXIT_ERROR)
        cat, scn = _parse_doc_type(doc_type, taxonomy)
        ext = raw_path.suffix.lower()
        if not is_supported_extension(ext, taxonomy, cat, scn):
            raise KBError(code="UNSUPPORTED_FORMAT", message=f"Unsupported extension '{ext}'.", exit_code=EXIT_ERROR)
        rel = raw_path.name
        base_skey = f"manual:{rel}"
        did = doc_id or make_doc_id(base_skey)
        units, parser_name, redactions = _dispatch_units(
            root=root,
            raw_path=raw_path,
            category=cat,
            scenario=scn,
            doc_id=did,
            source_id="manual",
            source_type="local_dir",
            source_key=base_skey,
            commit_sha="local",
            rel_path=rel,
            taxonomy=taxonomy,
        )
        pver = compute_pipeline_version(
            root,
            category=cat,
            scenario=scn,
            parser_name=parser_name,
            taxonomy=taxonomy,
            cli_version=__version__,
        )
        out_ids: list[str] = []
        is_multi = len(units) > 1 or (len(units) == 1 and units[0].sub_key is not None)
        for unit in units:
            u_skey = f"{base_skey}::{unit.sub_key}" if (is_multi and unit.sub_key) else base_skey
            u_did = did if not (is_multi and unit.sub_key) else make_doc_id(u_skey)
            _write_staged_unit(
                staging_root,
                doc_id=u_did,
                source_id="manual",
                source_type="local_dir",
                source_key=u_skey,
                raw_path=raw_path,
                rel_path=rel,
                category=cat,
                scenario=scn,
                owner=None,
                standard_source=None,
                commit_sha=None,
                commit_time=None,
                repo_url=None,
                branch=None,
                content_hash=unit.content_hash,
                pipeline_version=pver,
                parser_name=parser_name,
                redacted_count=int(unit.extra.get("redacted_count", redactions)),
                unit=unit,
            )
            out_ids.append(u_did)
        return {"processed": len(out_ids), "redactions": redactions, "doc_ids": out_ids, "failed": [], "skipped_units": 0, "deprecated_units": 0}

    state = load_sync_state(root)
    processed_docs: list[str] = []
    failed_docs: list[dict[str, str]] = []
    total_redactions = 0
    skipped_units = 0
    deprecated_units = 0

    for sid, src_state in (state.get("sources") or {}).items():
        if source_id is not None and sid != source_id:
            continue
        source_type = src_state.get("source_type", "local_dir")
        items = src_state.get("items") or {}
        children_by_parent: dict[str, dict[str, Any]] = {}
        for key, item in items.items():
            if parent_key := item.get("parent_source_key"):
                children_by_parent.setdefault(parent_key, {})[key] = item
        for skey, item in list(items.items()):
            # Child items produced by a previous split are managed via their parent item
            if item.get("parent_source_key"):
                continue
            if doc_id and item.get("doc_id") != doc_id:
                continue
            if source_keys is not None and skey not in source_keys:
                continue
            if changed and not doc_id and item.get("status") not in ("pending", "committing", "failed"):
                continue
            if item.get("status") == "deleted":
                continue

            raw_path = Path(item["raw_path"])
            try:
                if not raw_path.is_file():
                    raise FileNotFoundError(f"Source file missing: {raw_path}")
                ext = raw_path.suffix.lower()
                if not is_supported_extension(ext, taxonomy, item["category"], item["scenario"]):
                    item["status"] = "unsupported"
                    continue

                did = item["doc_id"]
                commit_sha = item.get("commit_sha") or "local"
                units, parser_name, redactions = _dispatch_units(
                    root=root,
                    raw_path=raw_path,
                    category=item["category"],
                    scenario=item["scenario"],
                    doc_id=did,
                    source_id=sid,
                    source_type=source_type,
                    source_key=item["source_key"],
                    commit_sha=commit_sha,
                    rel_path=item["rel_path"],
                    taxonomy=taxonomy,
                )
                total_redactions += redactions
                pver = compute_pipeline_version(
                    root,
                    category=item["category"],
                    scenario=item["scenario"],
                    parser_name=parser_name,
                    taxonomy=taxonomy,
                    cli_version=__version__,
                )

                children = children_by_parent.get(skey, {})
                units = _preserve_unit_keys(root, units, children)
                chosen_keys = {unit.sub_key for unit in units}
                if len(chosen_keys) != len(units):
                    raise KBError(
                        code="INVALID_PARSED_UNITS",
                        message=f"Parser '{parser_name}' produced conflicting existing unit identities.",
                        exit_code=EXIT_ERROR,
                    )
                is_multi = len(units) > 1 or units[0].sub_key is not None
                current_child_keys: set[str] = set()
                if not is_multi:
                    unit = units[0]
                    _write_staged_unit(
                        staging_root,
                        doc_id=did,
                        source_id=sid,
                        source_type=source_type,
                        source_key=item["source_key"],
                        raw_path=raw_path,
                        rel_path=item["rel_path"],
                        category=item["category"],
                        scenario=item["scenario"],
                        owner=item.get("owner"),
                        standard_source=item.get("standard_source"),
                        commit_sha=item.get("commit_sha"),
                        commit_time=item.get("commit_time"),
                        repo_url=item.get("repo_url"),
                        branch=item.get("branch"),
                        content_hash=item["content_hash"],
                        pipeline_version=pver,
                        parser_name=parser_name,
                        redacted_count=redactions,
                        unit=unit,
                        reactivate=bool(item.get("is_split_parent")),
                    )
                    item.pop("is_split_parent", None)
                    item.pop("deprecation_pending", None)
                    processed_docs.append(did)
                    if item.get("status") == "failed":
                        item["status"] = "pending"
                        item["error"] = None
                else:
                    child_updates: dict[str, dict[str, Any]] = {}
                    for unit in units:
                        child_skey = f"{skey}::{unit.sub_key}"
                        current_child_keys.add(child_skey)
                        existing_child = items.get(child_skey)
                        child_did = (existing_child or {}).get("doc_id") or make_doc_id(child_skey)

                        if (
                            changed
                            and existing_child
                            and existing_child.get("status") == "done"
                            and existing_child.get("content_hash") == unit.content_hash
                            and find_doc_dir(root, child_did) is not None
                        ):
                            skipped_units += 1
                            continue

                        child_updates[child_skey] = {
                            "source_key": child_skey,
                            "parent_source_key": skey,
                            "source_section": unit.source_section,
                            "doc_id": child_did,
                            "raw_path": str(raw_path),
                            "rel_path": item["rel_path"],
                            "category": item["category"],
                            "scenario": item["scenario"],
                            "owner": item.get("owner"),
                            "standard_source": item.get("standard_source"),
                            "content_hash": unit.content_hash,
                            "commit_sha": item.get("commit_sha"),
                            "commit_time": item.get("commit_time"),
                            "status": "pending",
                            "error": None,
                            "updated_at": utc_now_iso(),
                        }
                        _write_staged_unit(
                            staging_root,
                            doc_id=child_did,
                            source_id=sid,
                            source_type=source_type,
                            source_key=child_skey,
                            raw_path=raw_path,
                            rel_path=item["rel_path"],
                            category=item["category"],
                            scenario=item["scenario"],
                            owner=item.get("owner"),
                            standard_source=item.get("standard_source"),
                            commit_sha=item.get("commit_sha"),
                            commit_time=item.get("commit_time"),
                            repo_url=item.get("repo_url"),
                            branch=item.get("branch"),
                            content_hash=unit.content_hash,
                            pipeline_version=pver,
                            parser_name=parser_name,
                            redacted_count=int(unit.extra.get("redacted_count", 0)),
                            unit=unit,
                            reactivate=bool(existing_child and existing_child.get("status") == "deleted"),
                        )
                    items.update(child_updates)
                    processed_docs.extend(child["doc_id"] for child in child_updates.values())

                    item["is_split_parent"] = True
                    if find_doc_dir(root, did):
                        if defer_deprecation:
                            item["deprecation_pending"] = True
                        else:
                            deprecated_units += apply_pending_deprecation(root, item)
                    item["status"] = "pending" if defer_deprecation else "done"
                    item["error"] = None
                    item["updated_at"] = utc_now_iso()

                for child_key, child in children.items():
                    if child_key not in current_child_keys and child.get("status") != "deleted":
                        deprecated_units += mark_source_item_deleted(
                            root, child, defer_doc_writes=defer_deprecation,
                        )
            except Exception as exc:
                message = exc.message if isinstance(exc, KBError) else str(exc)
                item["status"] = "failed"
                item["error"] = message
                item["updated_at"] = utc_now_iso()
                failure = {"doc_id": item.get("doc_id", ""), "source_id": sid, "path": item["rel_path"], "error": message}
                if isinstance(exc, KBError):
                    failure["error_code"] = exc.code
                failed_docs.append(failure)

        if source_item_updates is not None:
            affected_keys = source_keys if source_keys is not None else items.keys()
            source_item_updates[sid] = {
                key: item for key, item in items.items()
                if key in affected_keys or item.get("parent_source_key") in affected_keys
            }

    if save_state:
        save_sync_state(root, state)
    return {
        "processed": len(processed_docs),
        "redactions": total_redactions,
        "doc_ids": processed_docs,
        "failed": failed_docs,
        "skipped_units": skipped_units,
        "deprecated_units": deprecated_units,
    }
