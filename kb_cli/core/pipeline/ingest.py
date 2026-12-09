"""Ingest stage: parser dispatch, pre-persistence redaction, multi-unit splitting, and AST extraction."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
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
from kb_cli.core.io_utils import atomic_write_json
from kb_cli.core.pipeline.sources import DEFAULT_UNIT_KEY, load_sync_state, save_sync_state
from kb_cli.core.pipeline.sync import mark_doc_deprecated
from kb_cli.core.redact import redact_text
from kb_cli.parsers import ensure_builtin_parsers_registered
from kb_cli.parsers.base import clamp_summary, require_parser
from kb_cli.parsers.models import ParsedUnit, ParserContext

_TEXT_ASSET_EXTENSIONS = {
    ".svg",
    ".drawio",
    ".puml",
    ".mmd",
    ".mermaid",
    ".txt",
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
}


@dataclass(frozen=True)
class SourceOrigin:
    """Explicit source identity passed into ingest_items for direct file ingestion."""

    source_id: str
    source_type: str
    source_key: str


def _redact_unit(unit: ParsedUnit) -> ParsedUnit:
    """Apply single-point sensitive-data redaction across unit text and text assets."""
    redacted_content, c_count = redact_text(unit.content)
    redacted_title, t_count = redact_text(unit.title)
    redacted_summary, s_count = redact_text(unit.summary)
    asset_count = 0
    redacted_assets: list[tuple[str, bytes]] = []
    for asset_name, asset_bytes in unit.assets:
        if Path(asset_name).suffix.lower() in _TEXT_ASSET_EXTENSIONS:
            text_asset = asset_bytes.decode("utf-8", errors="replace")
            red_asset, a_count = redact_text(text_asset)
            asset_count += a_count
            redacted_assets.append((asset_name, red_asset.encode("utf-8")))
        else:
            redacted_assets.append((asset_name, asset_bytes))
    redacted_symbols = []
    symbol_count = 0
    for sym in unit.symbols:
        if sym.signature:
            red_sig, sig_count = redact_text(sym.signature)
            symbol_count += sig_count
            redacted_symbols.append(replace(sym, signature=red_sig))
        else:
            redacted_symbols.append(sym)
    redacted_edges = []
    edge_count = 0
    for edge in unit.edges:
        red_target, e_count = redact_text(edge.target_name)
        edge_count += e_count
        redacted_edges.append(replace(edge, target_name=red_target) if e_count else edge)
    redacted_entities: list[str] = []
    entity_count = 0
    for ent in unit.entities:
        red_ent, ent_count = redact_text(ent)
        entity_count += ent_count
        redacted_entities.append(red_ent)
    redacted_tags: list[str] = []
    tag_count = 0
    for tag in unit.tags:
        red_tag, tg_count = redact_text(tag)
        tag_count += tg_count
        redacted_tags.append(red_tag)
    total = c_count + t_count + s_count + asset_count + symbol_count + edge_count + entity_count + tag_count
    return replace(
        unit,
        content=redacted_content,
        title=redacted_title,
        summary=redacted_summary,
        entities=redacted_entities,
        tags=redacted_tags,
        symbols=redacted_symbols,
        edges=redacted_edges,
        assets=redacted_assets,
        redacted_count=total,
    )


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
    """Parse, validate, and redact a source before staging any of its units."""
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
    if (
        not units
        or any(
            key is not None and (not isinstance(key, str) or not key.strip() or "::" in key)
            for key in keys
        )
        or (len(keys) > 1 and (None in keys or len(set(keys)) != len(keys)))
    ):
        raise KBError(
            code="INVALID_PARSED_UNITS",
            message=f"Parser '{parser_name}' must return at least one unit and unique non-empty keys for split units.",
            exit_code=EXIT_ERROR,
        )
    units = [_redact_unit(u) for u in units]
    redactions = sum(u.redacted_count for u in units)
    return units, parser_name, redactions


def _preserve_unit_keys(
    root: Path,
    units: list[ParsedUnit],
    existing_units: dict[str, dict[str, Any]],
) -> list[ParsedUnit]:
    """Reuse a unit's key when a parser still identifies its source section."""
    if not existing_units or not any(unit.source_section for unit in units):
        return units
    section_keys: dict[str, str] = {}
    for ukey, urec in existing_units.items():
        if ukey == DEFAULT_UNIT_KEY:
            continue
        section = urec.get("source_section")
        if section is None and urec.get("doc_id") and (ddir := find_doc_dir(root, urec["doc_id"])):
            meta_path = ddir / "doc.meta.json"
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                section = (meta.get("source") or {}).get("source_section")
        if section:
            section_keys[section] = ukey
    if len({unit.source_section for unit in units}) != len(units):
        return units
    return [
        replace(unit, sub_key=section_keys.get(unit.source_section, unit.sub_key))
        if unit.source_section
        else unit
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
        "redacted_text": unit.content,
        "content_kind": unit.content_kind,
        "has_assets": bool(unit.assets),
        "reactivate": reactivate,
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
    atomic_write_json(sdir / "ingested.json", payload)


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
    full: bool = False,
    doc_id: str | None = None,
    path: Path | None = None,
    doc_type: str | None = None,
    source_origin: SourceOrigin | None = None,
    source_id: str | None = None,
    source_keys: set[str] | None = None,
    staging_root: Path | None = None,
    defer_deprecation: bool = False,
    save_state: bool = True,
    source_file_updates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Ingest queued files (or a specific doc/file) into kb/sources/staging/ with redaction."""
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
        origin = source_origin or SourceOrigin(
            source_id="manual",
            source_type="local_dir",
            source_key=f"manual:{rel}",
        )
        base_skey = origin.source_key
        did = doc_id or make_doc_id(base_skey)
        units, parser_name, redactions = _dispatch_units(
            root=root,
            raw_path=raw_path,
            category=cat,
            scenario=scn,
            doc_id=did,
            source_id=origin.source_id,
            source_type=origin.source_type,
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
                source_id=origin.source_id,
                source_type=origin.source_type,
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
                redacted_count=unit.redacted_count,
                unit=unit,
            )
            out_ids.append(u_did)
        return {
            "processed": len(out_ids),
            "redactions": redactions,
            "doc_ids": out_ids,
            "failed": [],
            "skipped_units": 0,
            "deprecated_units": 0,
        }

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
        files_map = src_state.get("files") or {}
        for skey, frec in list(files_map.items()):
            if source_keys is not None and skey not in source_keys:
                continue
            units_map: dict[str, dict[str, Any]] = frec.setdefault("units", {})
            if doc_id:
                matches_doc = frec.get("doc_id") == doc_id or any(
                    u.get("doc_id") == doc_id for u in units_map.values()
                )
                if not matches_doc:
                    continue
            if changed and not doc_id:
                has_incomplete_unit = any(
                    u.get("status") in ("pending", "committing", "failed")
                    for u in units_map.values()
                )
                if frec.get("status") not in ("pending", "committing", "failed") and not has_incomplete_unit:
                    continue
            if frec.get("status") == "deleted":
                continue

            raw_path = Path(frec["raw_path"])
            try:
                if not raw_path.is_file():
                    raise FileNotFoundError(f"Source file missing: {raw_path}")
                ext = raw_path.suffix.lower()
                if not is_supported_extension(ext, taxonomy, frec["category"], frec["scenario"]):
                    frec["status"] = "unsupported"
                    continue

                did = frec["doc_id"]
                commit_sha = frec.get("commit_sha") or "local"
                units, parser_name, redactions = _dispatch_units(
                    root=root,
                    raw_path=raw_path,
                    category=frec["category"],
                    scenario=frec["scenario"],
                    doc_id=did,
                    source_id=sid,
                    source_type=source_type,
                    source_key=frec["source_key"],
                    commit_sha=commit_sha,
                    rel_path=frec["rel_path"],
                    taxonomy=taxonomy,
                )
                total_redactions += redactions
                pver = compute_pipeline_version(
                    root,
                    category=frec["category"],
                    scenario=frec["scenario"],
                    parser_name=parser_name,
                    taxonomy=taxonomy,
                    cli_version=__version__,
                )

                units = _preserve_unit_keys(root, units, units_map)
                chosen_keys = {unit.sub_key for unit in units}
                if len(chosen_keys) != len(units):
                    raise KBError(
                        code="INVALID_PARSED_UNITS",
                        message=f"Parser '{parser_name}' produced conflicting existing unit identities.",
                        exit_code=EXIT_ERROR,
                    )
                is_multi = len(units) > 1 or units[0].sub_key is not None
                now = utc_now_iso()
                current_unit_keys: set[str] = set()

                if not is_multi:
                    unit = units[0]
                    current_unit_keys.add(DEFAULT_UNIT_KEY)
                    unsplit = any(
                        ukey != DEFAULT_UNIT_KEY and urec.get("status") != "deleted"
                        for ukey, urec in units_map.items()
                    )
                    _write_staged_unit(
                        staging_root,
                        doc_id=did,
                        source_id=sid,
                        source_type=source_type,
                        source_key=frec["source_key"],
                        raw_path=raw_path,
                        rel_path=frec["rel_path"],
                        category=frec["category"],
                        scenario=frec["scenario"],
                        owner=frec.get("owner"),
                        standard_source=frec.get("standard_source"),
                        commit_sha=frec.get("commit_sha"),
                        commit_time=frec.get("commit_time"),
                        repo_url=frec.get("repo_url"),
                        branch=frec.get("branch"),
                        content_hash=frec["content_hash"],
                        pipeline_version=pver,
                        parser_name=parser_name,
                        redacted_count=unit.redacted_count,
                        unit=unit,
                        reactivate=unsplit,
                    )
                    units_map[DEFAULT_UNIT_KEY] = {
                        "unit_key": DEFAULT_UNIT_KEY,
                        "doc_id": did,
                        "source_key": frec["source_key"],
                        "status": "pending",
                        "content_hash": frec["content_hash"],
                        "pipeline_version": pver,
                        "source_section": unit.source_section,
                        "error": None,
                        "updated_at": now,
                    }
                    processed_docs.append(did)
                    frec["pipeline_version"] = pver
                    if frec.get("status") == "failed":
                        frec["status"] = "pending"
                        frec["error"] = None
                else:
                    for unit in units:
                        ukey = str(unit.sub_key)
                        current_unit_keys.add(ukey)
                        existing_u = units_map.get(ukey)
                        u_skey = f"{frec['source_key']}::{ukey}"
                        u_did = (
                            existing_u["doc_id"]
                            if existing_u and existing_u.get("doc_id")
                            else make_doc_id(u_skey)
                        )

                        if (
                            changed
                            and not full
                            and existing_u
                            and existing_u.get("status") in ("done", "pending_merge")
                            and existing_u.get("content_hash") == unit.content_hash
                            and existing_u.get("pipeline_version") == pver
                            and find_doc_dir(root, u_did) is not None
                        ):
                            skipped_units += 1
                            continue

                        units_map[ukey] = {
                            "unit_key": ukey,
                            "doc_id": u_did,
                            "source_key": u_skey,
                            "status": "pending",
                            "content_hash": unit.content_hash,
                            "pipeline_version": pver,
                            "source_section": unit.source_section,
                            "error": None,
                            "updated_at": now,
                        }
                        _write_staged_unit(
                            staging_root,
                            doc_id=u_did,
                            source_id=sid,
                            source_type=source_type,
                            source_key=u_skey,
                            raw_path=raw_path,
                            rel_path=frec["rel_path"],
                            category=frec["category"],
                            scenario=frec["scenario"],
                            owner=frec.get("owner"),
                            standard_source=frec.get("standard_source"),
                            commit_sha=frec.get("commit_sha"),
                            commit_time=frec.get("commit_time"),
                            repo_url=frec.get("repo_url"),
                            branch=frec.get("branch"),
                            content_hash=unit.content_hash,
                            pipeline_version=pver,
                            parser_name=parser_name,
                            redacted_count=unit.redacted_count,
                            unit=unit,
                        )
                        processed_docs.append(u_did)

                    frec["pipeline_version"] = pver
                    frec["status"] = "pending" if defer_deprecation else "done"
                    frec["error"] = None
                    frec["updated_at"] = now

                for ukey, old_u in list(units_map.items()):
                    if ukey not in current_unit_keys and old_u.get("status") != "deleted":
                        old_u["status"] = "deleted"
                        old_u["updated_at"] = now
                        deprecated_units += 1
                        if not defer_deprecation:
                            mark_doc_deprecated(root, old_u.get("doc_id"))

            except Exception as exc:
                message = exc.message if isinstance(exc, KBError) else str(exc)
                frec["status"] = "failed"
                frec["error"] = message
                frec["updated_at"] = utc_now_iso()
                failure = {
                    "doc_id": frec.get("doc_id", ""),
                    "source_id": sid,
                    "path": frec["rel_path"],
                    "error": message,
                }
                if isinstance(exc, KBError):
                    failure["error_code"] = exc.code
                failed_docs.append(failure)

        if source_file_updates is not None:
            affected_keys = source_keys if source_keys is not None else files_map.keys()
            source_file_updates[sid] = {
                key: frec for key, frec in files_map.items() if key in affected_keys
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
