"""Data models returned by language and document parsers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal


@dataclass
class CodeSymbol:
    symbol_id: str
    doc_id: str
    repo_id: str
    commit_sha: str
    file_path: str
    lang: str
    kind: str
    name: str
    qualified_name: str
    signature: str | None
    start_line: int
    end_line: int
    # Optional language-derived hints used for symbol-level tagging, e.g.
    # {"tags": ["req:interface_contract"], "routes": ["POST /orders"]}.
    hints: dict[str, Any] = field(default_factory=dict)


@dataclass
class CodeEdge:
    source_symbol_id: str
    edge_type: str
    target_symbol_id: str | None
    target_name: str
    resolution_status: str
    commit_sha: str
    file_path: str
    line_no: int
    col_no: int = 0


@dataclass
class ParseResult:
    title: str
    summary: str
    tags: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    symbols: list[CodeSymbol] = field(default_factory=list)
    edges: list[CodeEdge] = field(default_factory=list)
    sections_hint: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class ParserContext:
    """Context passed to BaseParser.parse()."""

    root: Path | None = None
    source_id: str = "local"
    source_type: str = "local_dir"
    source_key: str = ""
    doc_id: str = ""
    rel_path: str = ""
    category: str = "other"
    scenario: str = "config_files"
    commit_sha: str = "local"
    redact_sensitive: bool = True


@dataclass
class ParsedUnit:
    """Single parsed unit returned by BaseParser.parse().

    For single-document files, sub_key is None.
    For split multi-section / multi-sheet files, sub_key is a non-empty identifier
    used to form ``source_key + "::" + sub_key``.
    """

    sub_key: str | None
    title: str
    summary: str
    markdown_body: str
    content_hash: str
    tags: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    symbols: list[CodeSymbol] = field(default_factory=list)
    edges: list[CodeEdge] = field(default_factory=list)
    sections_hint: list[tuple[str, str]] = field(default_factory=list)
    assets: list[tuple[str, bytes]] = field(default_factory=list)
    source_section: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    body_format: Literal["markdown", "source_text"] = "markdown"

