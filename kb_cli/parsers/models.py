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


@dataclass
class ParsedUnit:
    """Single parsed unit returned by BaseParser.parse().

    For single-document files, sub_key is None.
    For split multi-section / multi-sheet files, sub_key is a non-empty identifier.
    """

    sub_key: str | None
    title: str
    summary: str
    content: str
    content_hash: str
    content_kind: Literal["markdown", "plain_text", "code_source"] = "markdown"
    redacted_count: int = 0
    tags: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    symbols: list[CodeSymbol] = field(default_factory=list)
    edges: list[CodeEdge] = field(default_factory=list)
    assets: list[tuple[str, bytes]] = field(default_factory=list)
    source_section: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

