"""Base parser interface and parser registry for kb-cli."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from kb_cli.core.doc_utils import sha256_text
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.redact import redact_text
from kb_cli.parsers.models import ParsedUnit, ParserContext, ParseResult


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

    @abstractmethod
    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        """Parse raw_path into one or more ParsedUnit items."""

    def parse_source_text(self, text: str, context: ParserContext) -> list[ParsedUnit]:
        """Parse a text source recovered from a committed revision."""
        with TemporaryDirectory(prefix="kb-parser-") as directory:
            source_path = Path(directory) / (Path(context.rel_path).name or "source.txt")
            redacted, _ = redact_text(text)
            source_path.write_text(redacted, encoding="utf-8")
            return self.parse(source_path, context)


class TextFunctionParserAdapter(BaseParser):
    """Adapt legacy text-based parse_* functions to BaseParser."""

    def __init__(
        self,
        name: str,
        fn: Callable[..., ParseResult],
        supported_extensions: tuple[str, ...] = (),
        mode: str = "code",
    ) -> None:
        self.name = name
        self._fn = fn
        self.supported_extensions = supported_extensions
        self._mode = mode

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        return self._parse_text(raw_text, context, context.rel_path or raw_path.name)

    def parse_source_text(self, text: str, context: ParserContext) -> list[ParsedUnit]:
        return self._parse_text(text, context, context.rel_path or "source.txt")

    def _parse_text(self, raw_text: str, context: ParserContext, file_path: str) -> list[ParsedUnit]:
        redacted_text, redactions = redact_text(raw_text)
        if self._mode == "code":
            res = self._fn(
                redacted_text,
                doc_id=context.doc_id,
                repo_id=context.source_id,
                commit_sha=context.commit_sha,
                file_path=file_path,
            )
        else:
            res = self._fn(
                redacted_text,
                category=context.category,
                scenario=context.scenario,
                file_path=file_path,
            )
        return [
            ParsedUnit(
                sub_key=None,
                title=res.title,
                summary=clamp_summary(res.summary),
                markdown_body=redacted_text,
                content_hash=sha256_text(raw_text),
                tags=list(res.tags),
                entities=list(res.entities),
                symbols=list(res.symbols),
                edges=list(res.edges),
                sections_hint=list(res.sections_hint),
                extra={"redacted_count": redactions},
                body_format="source_text",
            )
        ]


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
