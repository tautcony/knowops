"""Data models returned by language and document parsers."""

from __future__ import annotations

from dataclasses import dataclass, field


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
