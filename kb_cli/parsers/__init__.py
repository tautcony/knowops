"""Language and document parsers for kb-cli."""

from __future__ import annotations

from kb_cli.parsers.base import (
    BaseParser,
    TextFunctionParserAdapter,
    get_parser,
    list_registered_parsers,
    register_parser,
)
from kb_cli.core.doc_utils import GENERIC_CODE_EXTENSIONS, JS_TS_EXTENSIONS, VUE_EXTENSIONS
from kb_cli.parsers.code.generic import parse_generic_code
from kb_cli.parsers.code.java import parse_java
from kb_cli.parsers.code.js_ts import parse_js_ts
from kb_cli.parsers.code.pkg_prc import parse_pkg_prc
from kb_cli.parsers.code.python import parse_python
from kb_cli.parsers.code.shell import parse_shell
from kb_cli.parsers.code.sql import parse_sql
from kb_cli.parsers.ops.config_kv import ConfigKvParser
from kb_cli.parsers.docs.api import DocApiParser
from kb_cli.parsers.docs.diagram import DocDiagramParser
from kb_cli.parsers.docs.office import DocOfficeParser
from kb_cli.parsers.docs.table import DocTableParser
from kb_cli.parsers.ops.log_pattern import LogPatternParser
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext, ParseResult
from kb_cli.parsers.ops.release_artifact import ReleaseArtifactParser
from kb_cli.parsers.ops.release_log import ReleaseLogParser
from kb_cli.parsers.ops.release_scan import ReleaseScanParser
from kb_cli.parsers.ops.test_excel import TestExcelParser
from kb_cli.parsers.ops.test_issue import TestIssueParser
from kb_cli.parsers.docs.text import parse_plain_text

_INITIALIZED = False


def ensure_builtin_parsers_registered() -> None:
    """Register all built-in parsers once."""
    global _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True

    register_parser(TextFunctionParserAdapter("code_java", parse_java, (".java",), mode="code"))
    register_parser(TextFunctionParserAdapter("code_python", parse_python, (".py",), mode="code"))
    register_parser(TextFunctionParserAdapter("code_js_ts", parse_js_ts, (*JS_TS_EXTENSIONS, *VUE_EXTENSIONS), mode="code"))
    register_parser(TextFunctionParserAdapter("code_sql", parse_sql, (".sql",), mode="code"))
    register_parser(TextFunctionParserAdapter("code_shell", parse_shell, (".sh", ".bash"), mode="code"))
    register_parser(TextFunctionParserAdapter("code_pkg_prc", parse_pkg_prc, (".pkg", ".prc"), mode="code"))
    register_parser(TextFunctionParserAdapter("code_generic", parse_generic_code, GENERIC_CODE_EXTENSIONS, mode="code"))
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
