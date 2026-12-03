"""Ingest stage: whitelist dispatch, pre-persistence redaction, and CodeGraph extraction."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import (
    ALLOWED_PLAIN_EXTENSIONS,
    make_doc_id,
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
) -> ParseResult:
    if category == "code":
        if scenario == "java":
            return parse_java(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path)
        if scenario == "sql":
            return parse_sql(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path)
        if scenario == "shell":
            return parse_shell(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path)
        if scenario == "db_pkg_prc":
            return parse_pkg_prc(text, doc_id=doc_id, repo_id=source_id, commit_sha=commit_sha, file_path=rel_path)
    return parse_plain_text(text, category=category, scenario=scenario, file_path=rel_path)


def ingest_items(
    root: Path,
    *,
    changed: bool = True,
    doc_id: str | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Ingest queued items (or a specific doc/file) into sources/staging/ with redaction."""
    if path is not None:
        raw_path = path if path.is_absolute() else (root / path)
        if not raw_path.is_file():
            raise KBError(code="FILE_NOT_FOUND", message=f"File not found: {raw_path}", exit_code=EXIT_ERROR)
        ext = raw_path.suffix.lower()
        if ext not in ALLOWED_PLAIN_EXTENSIONS:
            raise KBError(code="UNSUPPORTED_FORMAT", message=f"Unsupported extension '{ext}' in M0.", exit_code=EXIT_ERROR)
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        redacted_text, redactions = redact_text(raw_text)
        rel = raw_path.name
        did = doc_id or make_doc_id(f"manual:{rel}")
        parsed = parse_plain_text(redacted_text, category="other", scenario="config_files", file_path=rel)
        sdir = staging_dir(root, did)
        sdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "doc_id": did,
            "source_id": "manual",
            "source_type": "local_dir",
            "source_key": f"manual:{rel}",
            "raw_path": str(raw_path),
            "rel_path": rel,
            "category": "other",
            "scenario": "config_files",
            "owner": None,
            "standard_source": None,
            "commit_sha": None,
            "commit_time": None,
            "content_hash": sha256_text(raw_text),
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
                parsed = _dispatch_parser(
                    text=redacted_text,
                    category=item["category"],
                    scenario=item["scenario"],
                    doc_id=did,
                    source_id=source_id,
                    commit_sha=commit_sha,
                    rel_path=item["rel_path"],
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
