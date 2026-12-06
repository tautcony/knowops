"""Generic fallback code parser for CodeGraph symbol, import, call, and config extraction."""

from __future__ import annotations

import re
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext

_GENERIC_CODE_EXT_LANG: dict[str, str] = {
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".scala": "scala",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".swift": "swift",
    ".lua": "lua",
    ".r": "r",
    ".groovy": "groovy",
}

_TYPE_DEF_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:public\s+|private\s+|protected\s+|internal\s+|abstract\s+|final\s+|sealed\s+|open\s+|data\s+)*"
    r"(class|interface|struct|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_TS_TYPE_RE = re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*=")
_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(struct|interface)\b")

_FUNC_DEF_PATTERNS = (
    # JS/TS: function foo(...) / export async function foo(...) / const foo = (...) =>
    re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\("),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?=>"),
    # Go: func (r *Recv) Name(...) / func Name(...)
    re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\("),
    # Rust: pub async fn name(...)
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\("),
    # Kotlin/Scala: fun name(...) / def name(...)
    re.compile(r"^\s*(?:(?:public|private|protected|internal|override|suspend|inline)\s+)*fun\s+(?:<[^>]*>\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\("),
    re.compile(r"^\s*(?:(?:public|private|protected|override)\s+)*def\s+([A-Za-z_][A-Za-z0-9_!?=]*)\b"),
    # PHP: function name(...)
    re.compile(r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*function\s+&?([A-Za-z_][A-Za-z0-9_]*)\s*\("),
)

_IMPORT_PATTERNS = (
    re.compile(r"""^\s*import\s+.*?\s+from\s+['"]([^'"]+)['"]"""),
    re.compile(r"""^\s*import\s+['"]([^'"]+)['"]"""),
    re.compile(r"""^\s*#include\s+[<"]([^>"]+)[>"]"""),
    re.compile(r"""^\s*use\s+([A-Za-z0-9_:]+)\s*;"""),
    re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)"""),
)

_ENV_PATTERNS = (
    re.compile(r"""process\.env\.([A-Z_][A-Z0-9_]*)"""),
    re.compile(r"""os\.Getenv\(\s*["']([A-Z0-9_]+)["']\s*\)"""),
    re.compile(r"""std::env::var\(\s*["']([A-Z0-9_]+)["']\s*\)"""),
    re.compile(r"""ENV\[\s*["']([A-Z0-9_]+)["']\s*\]"""),
)

_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_IGNORED_KEYWORDS = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "switch",
        "case",
        "return",
        "catch",
        "sizeof",
        "typeof",
        "new",
        "throw",
        "delete",
        "await",
        "import",
        "require",
        "function",
        "func",
        "fn",
        "def",
        "fun",
        "class",
        "struct",
        "interface",
        "enum",
        "match",
        "print",
        "println",
        "printf",
        "console",
    }
)


def detect_code_lang(file_path: str) -> str:
    ext = Path(file_path).suffix.lower()
    return _GENERIC_CODE_EXT_LANG.get(ext, ext.lstrip(".") or "code")


def _parse_generic_code_text(
    text: str,
    *,
    doc_id: str,
    repo_id: str,
    commit_sha: str,
    file_path: str,
) -> ParsedUnit:
    """Best-effort generic code parser extracting module/type/function symbols and edges."""
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    file_name = Path(file_path).name
    lang = detect_code_lang(file_path)
    mod_sym_id = f"{repo_id}::{file_path}"

    symbols: list[CodeSymbol] = [
        CodeSymbol(
            symbol_id=mod_sym_id,
            doc_id=doc_id,
            repo_id=repo_id,
            commit_sha=commit_sha,
            file_path=file_path,
            lang=lang,
            kind="module",
            name=file_name,
            qualified_name=file_path,
            signature=None,
            start_line=1,
            end_line=total_lines,
        )
    ]
    edges: list[CodeEdge] = []
    entities: list[str] = [file_name]

    current_sym_id = mod_sym_id
    current_fn_name = ""

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "/*", "*", "#!")):
            continue

        # Imports
        for ipat in _IMPORT_PATTERNS:
            im = ipat.search(line)
            if im:
                edges.append(
                    CodeEdge(
                        source_symbol_id=mod_sym_id,
                        edge_type="imports",
                        target_symbol_id=None,
                        target_name=im.group(1),
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=idx,
                        col_no=1,
                    )
                )

        # Env/config reads
        for epat in _ENV_PATTERNS:
            for em in epat.finditer(line):
                key = em.group(1)
                edges.append(
                    CodeEdge(
                        source_symbol_id=current_sym_id,
                        edge_type="uses_config",
                        target_symbol_id=None,
                        target_name=key,
                        resolution_status="resolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=idx,
                        col_no=em.start() + 1,
                    )
                )
                entities.append(key)

        # Type definitions
        tm = _TYPE_DEF_RE.match(line)
        if tm:
            tkind_raw, tname = tm.group(1), tm.group(2)
            tkind = "interface" if tkind_raw == "interface" else "class"
            tqname = f"{file_path}::{tname}"
            tsym_id = f"{repo_id}::{tqname}"
            symbols.append(
                CodeSymbol(
                    symbol_id=tsym_id,
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang=lang,
                    kind=tkind,
                    name=tname,
                    qualified_name=tqname,
                    signature=stripped[:160],
                    start_line=idx,
                    end_line=idx,
                )
            )
            entities.append(tname)
            continue

        go_tm = _GO_TYPE_RE.match(line) or _TS_TYPE_RE.match(line)
        if go_tm:
            tname = go_tm.group(1)
            tqname = f"{file_path}::{tname}"
            symbols.append(
                CodeSymbol(
                    symbol_id=f"{repo_id}::{tqname}",
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang=lang,
                    kind="class",
                    name=tname,
                    qualified_name=tqname,
                    signature=stripped[:160],
                    start_line=idx,
                    end_line=idx,
                )
            )
            entities.append(tname)
            continue

        # Function definitions
        matched_fn = None
        for fpat in _FUNC_DEF_PATTERNS:
            fm = fpat.match(line)
            if fm:
                matched_fn = fm.group(1)
                break
        if matched_fn and matched_fn not in _IGNORED_KEYWORDS:
            fqname = f"{file_path}::{matched_fn}"
            fsym_id = f"{repo_id}::{fqname}()"
            symbols.append(
                CodeSymbol(
                    symbol_id=fsym_id,
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang=lang,
                    kind="function",
                    name=matched_fn,
                    qualified_name=fqname,
                    signature=stripped[:160],
                    start_line=idx,
                    end_line=idx,
                )
            )
            entities.append(matched_fn)
            current_sym_id = fsym_id
            current_fn_name = matched_fn
            continue

        # Calls
        for cm in _CALL_RE.finditer(line):
            callee = cm.group(1)
            if callee in _IGNORED_KEYWORDS or callee == current_fn_name:
                continue
            edges.append(
                CodeEdge(
                    source_symbol_id=current_sym_id,
                    edge_type="calls",
                    target_symbol_id=None,
                    target_name=callee,
                    resolution_status="unresolved",
                    commit_sha=commit_sha,
                    file_path=file_path,
                    line_no=idx,
                    col_no=cm.start() + 1,
                )
            )

    type_count = sum(1 for s in symbols if s.kind in ("class", "interface"))
    fn_count = sum(1 for s in symbols if s.kind == "function")
    summary = f"{lang} file {file_name}: {type_count} type(s), {fn_count} function(s), {len(edges)} edge(s)."
    return ParsedUnit(
        sub_key=None,
        title=file_name,
        summary=clamp_summary(summary),
        content=text,
        content_hash=sha256_text(text),
        content_kind="code_source",
        tags=["code", lang],
        entities=list(dict.fromkeys(entities)),
        symbols=symbols,
        edges=edges,
    )


class GenericCodeParser(TextBaseParser):
    """Best-effort generic code parser for languages without dedicated AST parsers."""

    name = "code_generic"
    supported_extensions = tuple(sorted(_GENERIC_CODE_EXT_LANG.keys()))
    extension_languages = dict(_GENERIC_CODE_EXT_LANG)

    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        return [
            _parse_generic_code_text(
                raw_text,
                doc_id=context.doc_id,
                repo_id=context.source_id,
                commit_sha=context.commit_sha,
                file_path=context.rel_path or "source.go",
            )
        ]
