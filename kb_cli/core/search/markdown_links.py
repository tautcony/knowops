"""Project committed Markdown links into the document relationship index."""

from __future__ import annotations

import json
import posixpath
import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from sqlalchemy import select
from sqlalchemy.orm import Session

from kb_cli.core.models.index import DocsMeta

_DOC_ROUTE = re.compile(r"/docs/[a-z0-9][a-z0-9-]{2,96}")


def source_file_path(source: dict[str, Any]) -> str:
    """Recover the original source-relative path from committed metadata."""
    git_path = (source.get("git") or {}).get("file_path")
    if git_path:
        return str(git_path)
    logical_path = PurePosixPath(str(source["source_key"]).removeprefix(f"{source['source_id']}:"))
    raw_path = PurePosixPath(source.get("raw_path") or "")
    if not raw_path.name:
        return logical_path.as_posix()
    # Recover the versioned filename and leading dots dropped by source-key normalization.
    original_path = PurePosixPath(*raw_path.parts[-len(logical_path.parts):])
    if original_path.parent.as_posix().lstrip("./") == logical_path.parent.as_posix().lstrip("./"):
        return original_path.as_posix()
    # An explicitly updated file can come from another directory.
    return logical_path.with_name(raw_path.name).as_posix()


def _link_destination(href: str, source_path: str) -> str | None:
    try:
        url = urlsplit(href)
        path = unquote(url.path, errors="strict")
    except ValueError:
        return None
    if url.scheme or url.netloc or not path or path.endswith("/") or "\x00" in path:
        return None
    if _DOC_ROUTE.fullmatch(path):
        return path
    if path.startswith("/"):
        candidate = posixpath.normpath(path.lstrip("/"))
    else:
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), path))
    if candidate in {".", ".."} or candidate.startswith("../"):
        return None
    return candidate


def markdown_link_targets(body: str, source_path: str) -> list[str]:
    """Return source-relative destinations and explicit /docs/<id> routes."""
    if "[" not in body:
        return []
    parser = MarkdownIt("commonmark").enable("table")
    destinations: set[str] = set()
    for block in parser.parse(body):
        for token in block.children or ():
            if token.type == "link_open":
                target = _link_destination(token.attrGet("href") or "", source_path)
                if target:
                    destinations.add(target)
    return sorted(destinations)


def markdown_link_locations(body: str, source_path: str) -> list[dict[str, int | str]]:
    """Return every local Markdown link occurrence with a source line anchor."""
    if "[" not in body:
        return []
    parser = MarkdownIt("commonmark").enable("table")
    locations: list[dict[str, int | str]] = []
    for block in parser.parse(body):
        line = int((block.map or [0])[0]) + 1
        for token in block.children or ():
            if token.type != "link_open":
                continue
            target = _link_destination(token.attrGet("href") or "", source_path)
            if target:
                locations.append({"target": target, "line": line})
    return locations


def resolve_markdown_relations(session: Session) -> dict[tuple[str, str], str]:
    """Map ``(doc_id, link destination)`` to the one active document it resolves to.

    This is the single resolution rule for body links. The relationship index and
    the knowledge graph projection both call it, so a link is a relationship in
    either both or neither. A destination resolves only when the linking document
    and the target are active, the target is unique among active documents, and it
    is not the linking document itself.
    """
    rows = session.execute(
        select(
            DocsMeta.doc_id,
            DocsMeta.source_id,
            DocsMeta.source_file_path,
            DocsMeta.markdown_links_json,
        ).where(DocsMeta.status != "deprecated")
    ).all()
    active_ids = {doc_id for doc_id, *_ in rows}
    source_paths: dict[tuple[str, str], str | None] = {}
    for doc_id, source_id, source_path, _ in rows:
        if source_path:
            key = (source_id, source_path)
            source_paths[key] = None if key in source_paths else doc_id
    resolved: dict[tuple[str, str], str] = {}
    for doc_id, source_id, _, destinations in rows:
        for path in json.loads(destinations or "[]"):
            if path.startswith("/docs/"):
                target_id = path.removeprefix("/docs/")
                if target_id not in active_ids:
                    continue
            else:
                target_id = source_paths.get((source_id, path))
            if target_id and target_id != doc_id:
                resolved[(doc_id, path)] = target_id
    return resolved
