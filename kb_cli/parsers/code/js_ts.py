"""JavaScript / TypeScript / Vue script parser using tree-sitter for AST symbols, inheritance, calls, and config."""

from __future__ import annotations

import re
from pathlib import Path

import tree_sitter
import tree_sitter_javascript
import tree_sitter_typescript

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.code.hints import annotate_hints
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext

_JS_LANGUAGE = tree_sitter.Language(tree_sitter_javascript.language())
_TS_LANGUAGE = tree_sitter.Language(tree_sitter_typescript.language_typescript())
_TSX_LANGUAGE = tree_sitter.Language(tree_sitter_typescript.language_tsx())

_VUE_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

_IGNORED_NAMES = frozenset(
    {
        "constructor",
        "super",
        "require",
        "import",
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


def _select_ts_language(file_path: str, script_attrs: str = "") -> tree_sitter.Language:
    ext = Path(file_path).suffix.lower()
    if ext == ".tsx":
        return _TSX_LANGUAGE
    if ext in (".ts", ".mts", ".cts"):
        return _TS_LANGUAGE
    if ext == ".vue":
        attrs_lower = script_attrs.lower()
        if "tsx" in attrs_lower:
            return _TSX_LANGUAGE
        if "ts" in attrs_lower:
            return _TS_LANGUAGE
    return _JS_LANGUAGE


def _node_text(node: tree_sitter.Node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _first_line(node: tree_sitter.Node, src: bytes) -> str:
    return _node_text(node, src).splitlines()[0].strip()[:160]


def _unquote_string(node: tree_sitter.Node, src: bytes) -> str:
    raw = _node_text(node, src).strip()
    if len(raw) >= 2 and raw[0] in ("'", '"', "`") and raw[-1] == raw[0]:
        return raw[1:-1]
    return raw


def _child_by_type(node: tree_sitter.Node, *types: str) -> tree_sitter.Node | None:
    for child in node.children:
        if child.type in types:
            return child
    return None


def _strip_generic(name: str) -> str:
    return name.split("<", 1)[0].strip()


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

    script_text = text
    script_attrs = ""
    line_offset = 0
    if lang == "vue":
        m = _VUE_SCRIPT_RE.search(text)
        if m:
            script_attrs = m.group(1) or ""
            script_text = m.group(2)
            line_offset = text[: m.start(2)].count("\n")
        else:
            script_text = ""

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

    if script_text.strip():
        src = script_text.encode("utf-8", errors="replace")
        ts_lang = _select_ts_language(file_path, script_attrs)
        parser = tree_sitter.Parser(ts_lang)
        tree = parser.parse(src)

        def _visit(
            node: tree_sitter.Node,
            *,
            current_class: str | None,
            current_sym_id: str,
            current_fn_name: str,
        ) -> None:
            ntype = node.type
            start_line = node.start_point.row + 1 + line_offset
            end_line = node.end_point.row + 1 + line_offset

            # 1. Static ES import
            if ntype == "import_statement":
                str_node = _child_by_type(node, "string")
                if str_node is not None:
                    target = _unquote_string(str_node, src)
                    if target:
                        edges.append(
                            CodeEdge(
                                source_symbol_id=mod_sym_id,
                                edge_type="imports",
                                target_symbol_id=None,
                                target_name=target,
                                resolution_status="unresolved",
                                commit_sha=commit_sha,
                                file_path=file_path,
                                line_no=start_line,
                                col_no=str_node.start_point.column + 1,
                            )
                        )
                return

            # 2. Env / config access: process.env.KEY or import.meta.env.KEY
            if ntype == "member_expression":
                obj = node.child_by_field_name("object")
                prop = node.child_by_field_name("property")
                if obj is not None and prop is not None:
                    obj_text = _node_text(obj, src)
                    key = _node_text(prop, src)
                    if obj_text in ("process.env", "import.meta.env") and _ENV_KEY_RE.match(key):
                        edges.append(
                            CodeEdge(
                                source_symbol_id=current_sym_id,
                                edge_type="uses_config",
                                target_symbol_id=None,
                                target_name=key,
                                resolution_status="resolved",
                                commit_sha=commit_sha,
                                file_path=file_path,
                                line_no=start_line,
                                col_no=node.start_point.column + 1,
                            )
                        )
                        entities.append(key)
                        return

            # 3. Class declaration
            if ntype in ("class_declaration", "abstract_class_declaration"):
                name_node = node.child_by_field_name("name") or _child_by_type(node, "type_identifier", "identifier")
                if name_node is not None:
                    cname = _node_text(name_node, src)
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
                            signature=_first_line(node, src),
                            start_line=start_line,
                            end_line=end_line,
                        )
                    )
                    entities.append(cname)
                    heritage = _child_by_type(node, "class_heritage")
                    if heritage is not None:
                        _extract_class_heritage(heritage, csym_id, start_line)
                    body = node.child_by_field_name("body") or _child_by_type(node, "class_body")
                    if body is not None:
                        for child in body.children:
                            _visit(child, current_class=cname, current_sym_id=csym_id, current_fn_name="")
                    return

            # 4. Interface declaration
            if ntype == "interface_declaration":
                name_node = node.child_by_field_name("name") or _child_by_type(node, "type_identifier", "identifier")
                if name_node is not None:
                    iname = _node_text(name_node, src)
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
                            signature=_first_line(node, src),
                            start_line=start_line,
                            end_line=end_line,
                        )
                    )
                    entities.append(iname)
                    ext_clause = _child_by_type(node, "extends_type_clause")
                    if ext_clause is not None:
                        for child in ext_clause.children:
                            if child.type in ("type_identifier", "generic_type", "nested_type_identifier", "identifier"):
                                ext_name = _strip_generic(_node_text(child, src))
                                if ext_name:
                                    edges.append(
                                        CodeEdge(
                                            source_symbol_id=isym_id,
                                            edge_type="extends",
                                            target_symbol_id=None,
                                            target_name=ext_name,
                                            resolution_status="unresolved",
                                            commit_sha=commit_sha,
                                            file_path=file_path,
                                            line_no=start_line,
                                            col_no=child.start_point.column + 1,
                                        )
                                    )
                    return

            # 5. Type alias / Enum declaration
            if ntype in ("type_alias_declaration", "enum_declaration"):
                name_node = node.child_by_field_name("name") or _child_by_type(node, "type_identifier", "identifier")
                if name_node is not None:
                    tname = _node_text(name_node, src)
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
                            signature=_first_line(node, src),
                            start_line=start_line,
                            end_line=end_line,
                        )
                    )
                    entities.append(tname)
                    return

            # 6. Function declaration
            if ntype in ("function_declaration", "generator_function_declaration"):
                name_node = node.child_by_field_name("name") or _child_by_type(node, "identifier")
                if name_node is not None:
                    fn_name = _node_text(name_node, src)
                    if fn_name and fn_name not in _IGNORED_NAMES:
                        fqname = f"{file_path}::{fn_name}"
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
                                name=fn_name,
                                qualified_name=fqname,
                                signature=_first_line(node, src),
                                start_line=start_line,
                                end_line=end_line,
                            )
                        )
                        entities.append(fn_name)
                        body = node.child_by_field_name("body")
                        if body is not None:
                            _visit(body, current_class=None, current_sym_id=fsym_id, current_fn_name=fn_name)
                        return

            # 7. Arrow / function expression assigned to variable
            if ntype == "variable_declarator":
                name_node = node.child_by_field_name("name")
                value_node = node.child_by_field_name("value")
                if (
                    name_node is not None
                    and name_node.type == "identifier"
                    and value_node is not None
                    and value_node.type in ("arrow_function", "function_expression", "generator_function")
                ):
                    fn_name = _node_text(name_node, src)
                    if fn_name and fn_name not in _IGNORED_NAMES:
                        fqname = f"{file_path}::{fn_name}"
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
                                name=fn_name,
                                qualified_name=fqname,
                                signature=_first_line(node, src),
                                start_line=start_line,
                                end_line=end_line,
                            )
                        )
                        entities.append(fn_name)
                        _visit(value_node, current_class=None, current_sym_id=fsym_id, current_fn_name=fn_name)
                        return

            # 8. Method definition inside class
            if ntype == "method_definition" and current_class is not None:
                name_node = node.child_by_field_name("name") or _child_by_type(
                    node, "property_identifier", "private_property_identifier", "identifier"
                )
                if name_node is not None:
                    fn_name = _node_text(name_node, src)
                    if fn_name and fn_name not in _IGNORED_NAMES:
                        fqname = f"{file_path}::{current_class}.{fn_name}"
                        fsym_id = f"{repo_id}::{fqname}()"
                        symbols.append(
                            CodeSymbol(
                                symbol_id=fsym_id,
                                doc_id=doc_id,
                                repo_id=repo_id,
                                commit_sha=commit_sha,
                                file_path=file_path,
                                lang=lang,
                                kind="method",
                                name=fn_name,
                                qualified_name=fqname,
                                signature=_first_line(node, src),
                                start_line=start_line,
                                end_line=end_line,
                            )
                        )
                        entities.append(fn_name)
                        body = node.child_by_field_name("body")
                        if body is not None:
                            _visit(body, current_class=current_class, current_sym_id=fsym_id, current_fn_name=fn_name)
                        return

            # 9. Call expressions: require(), dynamic import(), and function/method calls
            if ntype == "call_expression":
                func_node = node.child_by_field_name("function")
                args_node = node.child_by_field_name("arguments")
                if func_node is not None:
                    callee = _node_text(func_node, src).strip()
                    if callee in ("require", "import") and args_node is not None:
                        str_arg = _child_by_type(args_node, "string")
                        if str_arg is not None:
                            target = _unquote_string(str_arg, src)
                            if target:
                                edges.append(
                                    CodeEdge(
                                        source_symbol_id=mod_sym_id,
                                        edge_type="imports",
                                        target_symbol_id=None,
                                        target_name=target,
                                        resolution_status="unresolved",
                                        commit_sha=commit_sha,
                                        file_path=file_path,
                                        line_no=start_line,
                                        col_no=node.start_point.column + 1,
                                    )
                                )
                    else:
                        short = callee.rsplit(".", 1)[-1]
                        if (
                            callee
                            and callee not in _IGNORED_NAMES
                            and short not in _IGNORED_NAMES
                            and short != current_fn_name
                            and "\n" not in callee
                            and len(callee) <= 120
                        ):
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
                                    line_no=start_line,
                                    col_no=node.start_point.column + 1,
                                )
                            )

            for child in node.children:
                _visit(
                    child,
                    current_class=current_class,
                    current_sym_id=current_sym_id,
                    current_fn_name=current_fn_name,
                )

        def _extract_class_heritage(heritage: tree_sitter.Node, csym_id: str, line_no: int) -> None:
            for child in heritage.children:
                if child.type == "extends_clause":
                    for target in child.children:
                        if target.type in ("identifier", "type_identifier", "member_expression", "generic_type"):
                            ext_name = _strip_generic(_node_text(target, src))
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
                                        line_no=line_no,
                                        col_no=target.start_point.column + 1,
                                    )
                                )
                            break
                elif child.type == "implements_clause":
                    for target in child.children:
                        if target.type in ("type_identifier", "generic_type", "nested_type_identifier", "identifier"):
                            iname = _strip_generic(_node_text(target, src))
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
                                        line_no=line_no,
                                        col_no=target.start_point.column + 1,
                                    )
                                )
                elif child.type in ("identifier", "member_expression"):
                    # JS class_heritage directly holds the superclass expression
                    ext_name = _strip_generic(_node_text(child, src))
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
                                line_no=line_no,
                                col_no=child.start_point.column + 1,
                            )
                        )

        _visit(tree.root_node, current_class=None, current_sym_id=mod_sym_id, current_fn_name="")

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
