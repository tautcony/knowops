"""Language and document parsers for kb-cli."""

from __future__ import annotations

from kb_cli.parsers.base import (
    BaseParser,
    TextFunctionParserAdapter,
    get_parser,
    list_registered_parsers,
    register_parser,
)
from kb_cli.parsers.code_java import parse_java
from kb_cli.parsers.code_pkg_prc import parse_pkg_prc
from kb_cli.parsers.code_shell import parse_shell
from kb_cli.parsers.code_sql import parse_sql
from kb_cli.parsers.config_kv import ConfigKvParser
from kb_cli.parsers.doc_api import DocApiParser
from kb_cli.parsers.doc_diagram import DocDiagramParser
from kb_cli.parsers.doc_office import DocOfficeParser
from kb_cli.parsers.doc_table import DocTableParser
from kb_cli.parsers.log_pattern import LogPatternParser
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext, ParseResult
from kb_cli.parsers.release_artifact import ReleaseArtifactParser
from kb_cli.parsers.release_log import ReleaseLogParser
from kb_cli.parsers.release_scan import ReleaseScanParser
from kb_cli.parsers.test_excel import TestExcelParser
from kb_cli.parsers.test_issue import TestIssueParser
from kb_cli.parsers.text import parse_plain_text

_INITIALIZED = False


def ensure_builtin_parsers_registered() -> None:
    """Register all built-in parsers once."""
    global _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True

    register_parser(TextFunctionParserAdapter("code_java", parse_java, (".java",), mode="code"))
    register_parser(TextFunctionParserAdapter("code_sql", parse_sql, (".sql",), mode="code"))
    register_parser(TextFunctionParserAdapter("code_shell", parse_shell, (".sh",), mode="code"))
    register_parser(TextFunctionParserAdapter("code_pkg_prc", parse_pkg_prc, (".pkg", ".prc"), mode="code"))
    register_parser(TextFunctionParserAdapter("text", parse_plain_text, (".md", ".txt"), mode="text"))

    register_parser(DocOfficeParser())
    register_parser(DocTableParser())
    register_parser(DocApiParser())
    register_parser(DocDiagramParser())
    register_parser(LogPatternParser())
    register_parser(ConfigKvParser())
    register_parser(TestExcelParser())
    register_parser(TestIssueParser())
    register_parser(ReleaseLogParser())
    register_parser(ReleaseArtifactParser())
    register_parser(ReleaseScanParser())


__all__ = [
    "BaseParser",
    "CodeEdge",
    "CodeSymbol",
    "ConfigKvParser",
    "DocApiParser",
    "DocDiagramParser",
    "DocOfficeParser",
    "DocTableParser",
    "LogPatternParser",
    "ParseResult",
    "ParsedUnit",
    "ParserContext",
    "ReleaseArtifactParser",
    "ReleaseLogParser",
    "ReleaseScanParser",
    "TestExcelParser",
    "TestIssueParser",
    "ensure_builtin_parsers_registered",
    "get_parser",
    "list_registered_parsers",
    "register_parser",
]
