"""Base parser interface and parser registry for kb-cli."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from tempfile import TemporaryDirectory

from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.parsers.models import ParsedUnit, ParserContext


def clamp_summary(text: str, fallback: str = "Structured document summary.") -> str:
    """Ensure summary satisfies meta.schema.json length constraints (10..600)."""
    cleaned = " ".join((text or "").split()).strip()
    if len(cleaned) < 10:
        cleaned = f"{cleaned} — {fallback}".strip(" —") if cleaned else fallback
    if len(cleaned) < 10:
        cleaned = (cleaned + " " + fallback)[:600]
    return cleaned[:590]


class BaseParser(ABC):
    """Unified parser plugin interface returning one or more ParsedUnit objects."""

    name: str = "base"
    supported_extensions: tuple[str, ...] = ()
    extension_languages: dict[str, str] = {}

    @abstractmethod
    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        """Parse raw_path into one or more ParsedUnit items."""

    def parse_source_text(self, text: str, context: ParserContext) -> list[ParsedUnit]:
        """Parse a text source recovered from a committed revision."""
        with TemporaryDirectory(prefix="kb-parser-") as directory:
            source_path = Path(directory) / (Path(context.rel_path).name or "source.txt")
            source_path.write_text(text, encoding="utf-8")
            return self.parse(source_path, context)


class TextBaseParser(BaseParser, ABC):
    """Base parser for UTF-8 text and source-code files."""

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        return self.parse_text(raw_text, context)

    def parse_source_text(self, text: str, context: ParserContext) -> list[ParsedUnit]:
        return self.parse_text(text, context)

    @abstractmethod
    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        """Parse raw UTF-8 text into one or more ParsedUnit items."""


_PARSER_REGISTRY: dict[str, BaseParser] = {}


def register_parser(parser: BaseParser) -> BaseParser:
    """Register a BaseParser instance by its name."""
    _PARSER_REGISTRY[parser.name] = parser
    return parser


def get_parser(name: str) -> BaseParser | None:
    """Look up a registered parser by name."""
    return _PARSER_REGISTRY.get(name)


def require_parser(name: str) -> BaseParser:
    parser = get_parser(name)
    if parser is None:
        raise KBError(code="PARSER_NOT_FOUND", message=f"Parser '{name}' is not registered.", exit_code=EXIT_ERROR)
    return parser


def list_registered_parsers() -> dict[str, BaseParser]:
    """Return a copy of the registered parsers map."""
    return dict(_PARSER_REGISTRY)


def resolve_extension_language(ext: str, parser_name: str | None = None) -> str:
    """Resolve fenced code block language for a file extension from registered parsers."""
    norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}" if ext else ""
    if not norm:
        return "text"
    if parser_name:
        parser = get_parser(parser_name)
        if parser and norm in parser.extension_languages:
            return parser.extension_languages[norm]
    for parser in _PARSER_REGISTRY.values():
        if norm in parser.extension_languages:
            return parser.extension_languages[norm]
    return "text"
