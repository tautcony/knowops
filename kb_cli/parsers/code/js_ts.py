"""JavaScript / TypeScript / Vue script parser for CodeGraph symbols, inheritance, calls, and config."""

from __future__ import annotations

import re
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.code.hints import annotate_hints
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext

_VUE_SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)

_IMPORT_FROM_RE = re.compile(r"""^\s*import\s+.*?\s+from\s+['"]([^'"]+)['"]""")
_IMPORT_BARE_RE = re.compile(r"""^\s*import\s+['"]([^'"]+)['"]""")
_REQUIRE_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_DYNAMIC_IMPORT_RE = re.compile(r"""import\(\s*['"]([^'"]+)['"]\s*\)""")

_CLASS_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    r"(?:\s+extends\s+([A-Za-z_$][A-Za-z0-9_$.]*))?"
    r"(?:\s+implements\s+([A-Za-z0-9_$,.\s<>]+))?"
)
_IFACE_RE = re.compile(
    r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    r"(?:\s+extends\s+([A-Za-z0-9_$,.\s<>]+))?"
)
_TYPE_ENUM_RE = re.compile(r"^\s*(?:export\s+)?(?:type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b")

_FUNC_RE = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\(")
_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=>"
)
_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|async|override|readonly|get|set)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::[^{;]+)?\{"
)

_ENV_PATTERNS = (
    re.compile(r"""process\.env\.([A-Z_][A-Z0-9_]*)"""),
    re.compile(r"""import\.meta\.env\.([A-Z_][A-Z0-9_]*)"""),
)

_CALL_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$.]*)\s*\(")
_IGNORED_NAMES = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "switch",
        "case",
        "return",
        "catch",
        "typeof",
        "new",
        "throw",
        "delete",
        "await",
        "import",
        "require",
        "function",
        "class",
        "interface",
        "enum",
        "type",
        "export",
        "default",
        "const",
        "let",
        "var",
        "constructor",
        "super",
        "console.log",
        "console.warn",
        "console.error",
        "Promise.all",
        "JSON.parse",
        "JSON.stringify",
        "Object.keys",
        "Object.entries",
        "Array.isArray",
    }
)


def _detect_js_ts_lang(file_path: str) -> str:
    ext = Path(file_path).suffix.lower()
    if ext in (".ts", ".tsx", ".mts", ".cts"):
        return "typescript"
    if ext == ".vue":
        return "vue"
    return "javascript"


def _parse_js_ts_text(
    text: str,
    *,
    doc_id: str,
    repo_id: str,
    commit_sha: str,
    file_path: str,
) -> ParsedUnit:
    """Parse JS/TS/Vue source into CodeSymbols, CodeEdges, entities, and summary."""
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    file_name = Path(file_path).name
    lang = _detect_js_ts_lang(file_path)
    mod_sym_id = f"{repo_id}::{file_path}"

    # For .vue SFCs, parse only <script> blocks while preserving approximate line numbers
    parse_lines = lines
    if lang == "vue":
        m = _VUE_SCRIPT_RE.search(text)
        if m:
            prefix_newlines = text[: m.start(1)].count("\n")
            parse_lines = [""] * prefix_newlines + m.group(1).splitlines()
        else:
            parse_lines = []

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

    current_class: str | None = None
    current_sym_id = mod_sym_id
    current_fn_name = ""
    brace_depth = 0
    class_depth = 0

    for idx, line in enumerate(parse_lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "/*", "*")):
            brace_depth += line.count("{") - line.count("}")
            if current_class and brace_depth < class_depth:
                current_class = None
            continue

        # Imports
        for ipat in (_IMPORT_FROM_RE, _IMPORT_BARE_RE, _REQUIRE_RE, _DYNAMIC_IMPORT_RE):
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

        # Env / config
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

        # Class / Interface / Type / Enum
        cm = _CLASS_RE.match(line)
        if cm:
            cname, ext_name, impl_raw = cm.group(1), cm.group(2), cm.group(3)
            cqname = f"{file_path}::{cname}"
            csym_id = f"{repo_id}::{cqname}"
            symbols.append(
                CodeSymbol(
                    symbol_id=csym_id,
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang=lang,
                    kind="class",
                    name=cname,
                    qualified_name=cqname,
                    signature=stripped[:160],
                    start_line=idx,
                    end_line=idx,
                )
            )
            entities.append(cname)
            sections_hint_unused = None
            if ext_name:
                edges.append(
                    CodeEdge(
                        source_symbol_id=csym_id,
                        edge_type="extends",
                        target_symbol_id=None,
                        target_name=ext_name,
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=idx,
                        col_no=1,
                    )
                )
            if impl_raw:
                for iface in impl_raw.split(","):
                    iname = iface.strip().split("<")[0].strip()
                    if iname:
                        edges.append(
                            CodeEdge(
                                source_symbol_id=csym_id,
                                edge_type="implements",
                                target_symbol_id=None,
                                target_name=iname,
                                resolution_status="unresolved",
                                commit_sha=commit_sha,
                                file_path=file_path,
                                line_no=idx,
                                col_no=1,
                            )
                        )
            brace_depth += line.count("{") - line.count("}")
            current_class = cname
            class_depth = brace_depth
            current_sym_id = csym_id
            continue

        ifm = _IFACE_RE.match(line)
        if ifm:
            iname, ext_raw = ifm.group(1), ifm.group(2)
            iqname = f"{file_path}::{iname}"
            isym_id = f"{repo_id}::{iqname}"
            symbols.append(
                CodeSymbol(
                    symbol_id=isym_id,
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang=lang,
                    kind="interface",
                    name=iname,
                    qualified_name=iqname,
                    signature=stripped[:160],
                    start_line=idx,
                    end_line=idx,
                )
            )
            entities.append(iname)
            pass
            if ext_raw:
                for ext_i in ext_raw.split(","):
                    en = ext_i.strip().split("<")[0].strip()
                    if en:
                        edges.append(
                            CodeEdge(
                                source_symbol_id=isym_id,
                                edge_type="extends",
                                target_symbol_id=None,
                                target_name=en,
                                resolution_status="unresolved",
                                commit_sha=commit_sha,
                                file_path=file_path,
                                line_no=idx,
                                col_no=1,
                            )
                        )
            brace_depth += line.count("{") - line.count("}")
            continue

        tem = _TYPE_ENUM_RE.match(line)
        if tem:
            tname = tem.group(1)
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
            pass
            brace_depth += line.count("{") - line.count("}")
            continue

        # Functions / Arrow functions / Methods
        fn_name = None
        fn_kind = "function"
        fm = _FUNC_RE.match(line) or _ARROW_RE.match(line)
        if fm:
            fn_name = fm.group(1)
        elif current_class:
            mm = _METHOD_RE.match(line)
            if mm and mm.group(1) not in _IGNORED_NAMES:
                fn_name = mm.group(1)
                fn_kind = "method"

        if fn_name and fn_name not in _IGNORED_NAMES:
            fqname = f"{file_path}::{current_class}.{fn_name}" if (current_class and fn_kind == "method") else f"{file_path}::{fn_name}"
            fsym_id = f"{repo_id}::{fqname}()"
            symbols.append(
                CodeSymbol(
                    symbol_id=fsym_id,
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang=lang,
                    kind=fn_kind,
                    name=fn_name,
                    qualified_name=fqname,
                    signature=stripped[:160],
                    start_line=idx,
                    end_line=idx,
                )
            )
            entities.append(fn_name)
            pass
            current_sym_id = fsym_id
            current_fn_name = fn_name
            brace_depth += line.count("{") - line.count("}")
            continue

        # Calls
        for call_m in _CALL_RE.finditer(line):
            callee = call_m.group(1)
            short = callee.rsplit(".", 1)[-1]
            if callee in _IGNORED_NAMES or short in _IGNORED_NAMES or short == current_fn_name:
                continue
            target = short if callee.startswith("this.") else callee
            edges.append(
                CodeEdge(
                    source_symbol_id=current_sym_id,
                    edge_type="calls",
                    target_symbol_id=None,
                    target_name=target,
                    resolution_status="unresolved",
                    commit_sha=commit_sha,
                    file_path=file_path,
                    line_no=idx,
                    col_no=call_m.start() + 1,
                )
            )

        brace_depth += line.count("{") - line.count("}")
        if current_class and brace_depth < class_depth:
            current_class = None

    annotate_hints(symbols, text, lang)
    type_count = sum(1 for s in symbols if s.kind in ("class", "interface"))
    fn_count = sum(1 for s in symbols if s.kind in ("function", "method"))
    summary = f"{lang} module {file_name}: {type_count} type(s), {fn_count} function(s)/method(s), {len(edges)} edge(s)."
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


class JsTsCodeParser(TextBaseParser):
    """Parse JS/TS/Vue source files into CodeSymbols and CodeEdges."""

    name = "code_js_ts"
    supported_extensions = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue")
    extension_languages = {
        ".js": "javascript",
        ".jsx": "jsx",
        ".ts": "typescript",
        ".tsx": "tsx",
        ".mjs": "javascript",
        ".cjs": "javascript",
        ".vue": "vue",
    }

    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        return [
            _parse_js_ts_text(
                raw_text,
                doc_id=context.doc_id,
                repo_id=context.source_id,
                commit_sha=context.commit_sha,
                file_path=context.rel_path or "module.ts",
            )
        ]
