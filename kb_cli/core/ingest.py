"""Ingest stage: whitelist dispatch, pre-persistence redaction, and CodeGraph extraction."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from kb_cli import __version__
from kb_cli.core.config import load_taxonomy
from kb_cli.core.doc_utils import (
    ALLOWED_PLAIN_EXTENSIONS,
    compute_pipeline_version,
    make_doc_id,
    resolve_parser_name,
    sha256_text,
    staging_dir,
    utc_now_iso,
)
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.redact import redact_text
from kb_cli.core.sources import load_sync_state, save_sync_state
from kb_cli.parsers.code_java import parse_java
from kb_cli.parsers.code_pkg_prc import parse_pkg_prc
from kb_cli.parsers.code_shell import parse_shell
from kb_cli.parsers.code_sql import parse_sql
from kb_cli.parsers.models import ParseResult
from kb_cli.parsers.text import parse_plain_text


def _dispatch_parser(
    *,
    text: str,
    category: str,
    scenario: str,
    doc_id: str,
    source_id: str,
    commit_sha: str,
    rel_path: str,
    taxonomy: dict[str, Any],
) -> tuple[ParseResult, str]:
    parser_name = resolve_parser_name(taxonomy, category, scenario, rel_path)
    if parser_name == "code_java":
        return parse_java(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path), parser_name
    if parser_name == "code_sql":
        return parse_sql(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path), parser_name
    if parser_name == "code_shell":
        return parse_shell(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path), parser_name
    if parser_name == "code_pkg_prc":
        return parse_pkg_prc(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path), parser_name
    return parse_plain_text(text, category=category, scenario=scenario, file_path=rel_path), parser_name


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
) -> dict[str, Any]:
    """Ingest queued items (or a specific doc/file) into sources/staging/ with redaction."""
    taxonomy = load_taxonomy(root)
    if path is not None:
        raw_path = path if path.is_absolute() else (root / path)
        if not raw_path.is_file():
            raise KBError(code="FILE_NOT_FOUND", message=f"File not found: {raw_path}", exit_code=EXIT_ERROR)
        ext = raw_path.suffix.lower()
        if ext not in ALLOWED_PLAIN_EXTENSIONS:
            raise KBError(code="UNSUPPORTED_FORMAT", message=f"Unsupported extension '{ext}' in M0.", exit_code=EXIT_ERROR)
        cat, scn = _parse_doc_type(doc_type, taxonomy)
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        redacted_text, redactions = redact_text(raw_text)
        rel = raw_path.name
        did = doc_id or make_doc_id(f"manual:{rel}")
        parsed, parser_name = _dispatch_parser(
            text=redacted_text,
            category=cat,
            scenario=scn,
            doc_id=did,
            source_id="manual",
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
        sdir = staging_dir(root, did)
        sdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "doc_id": did,
            "source_id": "manual",
            "source_type": "local_dir",
            "source_key": f"manual:{rel}",
            "raw_path": str(raw_path),
            "rel_path": rel,
            "category": cat,
            "scenario": scn,
            "owner": None,
            "standard_source": None,
            "commit_sha": None,
            "commit_time": None,
            "content_hash": sha256_text(raw_text),
            "pipeline_version": pver,
            "parser_name": parser_name,
            "redacted_count": redactions,
            "redacted_text": redacted_text,
            "parse_result": {
                "title": parsed.title,
                "summary": parsed.summary,
                "tags": parsed.tags,
                "entities": parsed.entities,
                "symbols": [asdict(s) for s in parsed.symbols],
                "edges": [asdict(e) for e in parsed.edges],
            },
            "ingested_at": utc_now_iso(),
        }
        (sdir / "ingested.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"processed": 1, "redactions": redactions, "doc_ids": [did], "failed": []}

    state = load_sync_state(root)
    processed_docs: list[str] = []
    failed_docs: list[dict[str, str]] = []
    total_redactions = 0

    for source_id, src_state in (state.get("sources") or {}).items():
        source_type = src_state.get("source_type", "local_dir")
        items = src_state.get("items") or {}
        for _skey, item in items.items():
            if doc_id and item.get("doc_id") != doc_id:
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
                if ext not in ALLOWED_PLAIN_EXTENSIONS:
                    item["status"] = "unsupported"
                    continue

                raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
                redacted_text, redactions = redact_text(raw_text)
                total_redactions += redactions

                did = item["doc_id"]
                commit_sha = item.get("commit_sha") or "local"
                parsed, parser_name = _dispatch_parser(
                    text=redacted_text,
                    category=item["category"],
                    scenario=item["scenario"],
                    doc_id=did,
                    source_id=source_id,
                    commit_sha=commit_sha,
                    rel_path=item["rel_path"],
                    taxonomy=taxonomy,
                )
                pver = compute_pipeline_version(
                    root,
                    category=item["category"],
                    scenario=item["scenario"],
                    parser_name=parser_name,
                    taxonomy=taxonomy,
                    cli_version=__version__,
                )

                sdir = staging_dir(root, did)
                sdir.mkdir(parents=True, exist_ok=True)
                payload = {
                    "doc_id": did,
                    "source_id": source_id,
                    "source_type": source_type,
                    "source_key": item["source_key"],
                    "raw_path": str(raw_path),
                    "rel_path": item["rel_path"],
                    "category": item["category"],
                    "scenario": item["scenario"],
                    "owner": item.get("owner"),
                    "standard_source": item.get("standard_source"),
                    "commit_sha": item.get("commit_sha"),
                    "commit_time": item.get("commit_time"),
                    "content_hash": item["content_hash"],
                    "pipeline_version": pver,
                    "parser_name": parser_name,
                    "redacted_count": redactions,
                    "redacted_text": redacted_text,
                    "parse_result": {
                        "title": parsed.title,
                        "summary": parsed.summary,
                        "tags": parsed.tags,
                        "entities": parsed.entities,
                        "symbols": [asdict(s) for s in parsed.symbols],
                        "edges": [asdict(e) for e in parsed.edges],
                    },
                    "ingested_at": utc_now_iso(),
                }
                (sdir / "ingested.json").write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                processed_docs.append(did)
            except Exception as exc:
                item["status"] = "failed"
                item["error"] = str(exc)
                item["updated_at"] = utc_now_iso()
                failed_docs.append({"doc_id": item.get("doc_id", ""), "error": str(exc)})

    save_sync_state(root, state)
    return {
        "processed": len(processed_docs),
        "redactions": total_redactions,
        "doc_ids": processed_docs,
        "failed": failed_docs,
    }
