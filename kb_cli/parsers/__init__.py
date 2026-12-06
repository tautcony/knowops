"""Language and document parsers for kb-cli."""

from __future__ import annotations

from kb_cli.parsers.base import (
    BaseParser,
    TextBaseParser,
    get_parser,
    list_registered_parsers,
    register_parser,
    resolve_extension_language,
)
from kb_cli.parsers.code.generic import GenericCodeParser
from kb_cli.parsers.code.java import JavaCodeParser
from kb_cli.parsers.code.js_ts import JsTsCodeParser
from kb_cli.parsers.code.pkg_prc import PkgPrcCodeParser
from kb_cli.parsers.code.python import PythonCodeParser
from kb_cli.parsers.code.shell import ShellCodeParser
from kb_cli.parsers.code.sql import SqlCodeParser
from kb_cli.parsers.ops.config_kv import ConfigKvParser
from kb_cli.parsers.docs.api import DocApiParser
from kb_cli.parsers.docs.diagram import DocDiagramParser
from kb_cli.parsers.docs.office import DocOfficeParser
from kb_cli.parsers.docs.table import DocTableParser
from kb_cli.parsers.ops.log_pattern import LogPatternParser
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext
from kb_cli.parsers.ops.release_artifact import ReleaseArtifactParser
from kb_cli.parsers.ops.release_log import ReleaseLogParser
from kb_cli.parsers.ops.release_scan import ReleaseScanParser
from kb_cli.parsers.ops.test_excel import TestExcelParser
from kb_cli.parsers.ops.test_issue import TestIssueParser
from kb_cli.parsers.docs.text import PlainTextParser

_INITIALIZED = False


def ensure_builtin_parsers_registered() -> None:
    """Register all built-in parsers once."""
    global _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True

    register_parser(JavaCodeParser())
    register_parser(PythonCodeParser())
    register_parser(JsTsCodeParser())
    register_parser(SqlCodeParser())
    register_parser(ShellCodeParser())
    register_parser(PkgPrcCodeParser())
    register_parser(GenericCodeParser())
    register_parser(PlainTextParser())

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
    "GenericCodeParser",
    "JavaCodeParser",
    "JsTsCodeParser",
    "LogPatternParser",
    "ParsedUnit",
    "ParserContext",
    "PkgPrcCodeParser",
    "PlainTextParser",
    "PythonCodeParser",
    "ReleaseArtifactParser",
    "ReleaseLogParser",
    "ReleaseScanParser",
    "ShellCodeParser",
    "SqlCodeParser",
    "TestExcelParser",
    "TestIssueParser",
    "TextBaseParser",
    "ensure_builtin_parsers_registered",
    "get_parser",
    "list_registered_parsers",
    "register_parser",
    "resolve_extension_language",
]
