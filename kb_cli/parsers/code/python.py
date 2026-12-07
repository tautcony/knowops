"""Python AST parser for AST symbol, inheritance, call, import, and config extraction."""

from __future__ import annotations

import ast
from pathlib import Path
import threading
import warnings

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.code.hints import annotate_hints
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext

_AST_PARSE_LOCK = threading.Lock()

_IGNORED_CALLS = frozenset(
    {
        "print",
        "len",
        "str",
        "int",
        "float",
        "bool",
        "list",
        "dict",
        "set",
        "tuple",
        "range",
        "enumerate",
        "zip",
        "map",
        "filter",
        "sorted",
        "reversed",
        "any",
        "all",
        "isinstance",
        "issubclass",
        "hasattr",
        "getattr",
        "setattr",
        "super",
        "type",
        "repr",
        "min",
        "max",
        "sum",
        "abs",
        "round",
    }
)


def _module_qname(file_path: str) -> str:
    p = Path(file_path.replace("\\", "/"))
    parts = list(p.parts)
    if parts and parts[-1].endswith(".py"):
        stem = parts[-1][:-3]
        if stem == "__init__":
            parts = parts[:-1]
        else:
            parts[-1] = stem
    clean = [seg for seg in parts if seg and seg not in (".", "..")]
    return ".".join(clean) or p.stem


def _expr_name(node: ast.AST | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _expr_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Subscript):
        return _expr_name(node.value)
    return ""


def _format_args(args: ast.arguments) -> str:
    names: list[str] = []
    for a in getattr(args, "posonlyargs", []):
        names.append(a.arg)
    for a in args.args:
        names.append(a.arg)
    if args.vararg:
        names.append(f"*{args.vararg.arg}")
    for a in args.kwonlyargs:
        names.append(a.arg)
    if args.kwarg:
        names.append(f"**{args.kwarg.arg}")
    return ", ".join(names)


def _parse_python_text(
    text: str,
    *,
    doc_id: str,
    repo_id: str,
    commit_sha: str,
    file_path: str,
) -> ParsedUnit:
    """Parse Python source into CodeSymbols, CodeEdges, entities, and summary."""
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    mod_name = _module_qname(file_path)
    mod_sym_id = f"{repo_id}::{mod_name}"
    file_name = Path(file_path).name

    symbols: list[CodeSymbol] = [
        CodeSymbol(
            symbol_id=mod_sym_id,
            doc_id=doc_id,
            repo_id=repo_id,
            commit_sha=commit_sha,
            file_path=file_path,
            lang="python",
            kind="module",
            name=file_name,
            qualified_name=mod_name,
            signature=None,
            start_line=1,
            end_line=total_lines,
        )
    ]
    edges: list[CodeEdge] = []
    entities: list[str] = [mod_name]

    try:
        with _AST_PARSE_LOCK, warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text, filename=file_path)
    except SyntaxError:
        return ParsedUnit(
            sub_key=None,
            title=file_name,
            summary=clamp_summary(f"Python module {mod_name} ({total_lines} lines, syntax fallback)."),
            content=text,
            content_hash=sha256_text(text),
            content_kind="code_source",
            tags=["code", "python"],
            entities=entities,
            symbols=symbols,
            edges=edges,
        )

    def _visit_calls_and_configs(node: ast.AST, scope_sym_id: str) -> None:
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                cname = _expr_name(child.func)
                if not cname:
                    continue
                if cname in ("os.getenv", "os.environ.get") and child.args:
                    arg0 = child.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        edges.append(
                            CodeEdge(
                                source_symbol_id=scope_sym_id,
                                edge_type="uses_config",
                                target_symbol_id=None,
                                target_name=arg0.value,
                                resolution_status="resolved",
                                commit_sha=commit_sha,
                                file_path=file_path,
                                line_no=getattr(child, "lineno", 1),
                                col_no=getattr(child, "col_offset", 0) + 1,
                            )
                        )
                        entities.append(arg0.value)
                        continue
                short = cname.rsplit(".", 1)[-1]
                if short in _IGNORED_CALLS:
                    continue
                target = short if cname.startswith(("self.", "cls.")) else cname
                edges.append(
                    CodeEdge(
                        source_symbol_id=scope_sym_id,
                        edge_type="calls",
                        target_symbol_id=None,
                        target_name=target,
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=getattr(child, "lineno", 1),
                        col_no=getattr(child, "col_offset", 0) + 1,
                    )
                )
            elif isinstance(child, ast.Subscript) and _expr_name(child.value) == "os.environ":
                slc = child.slice
                if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
                    edges.append(
                        CodeEdge(
                            source_symbol_id=scope_sym_id,
                            edge_type="uses_config",
                            target_symbol_id=None,
                            target_name=slc.value,
                            resolution_status="resolved",
                            commit_sha=commit_sha,
                            file_path=file_path,
                            line_no=getattr(child, "lineno", 1),
                            col_no=getattr(child, "col_offset", 0) + 1,
                        )
                    )
                    entities.append(slc.value)

    def _visit_body(body: list[ast.stmt], parent_qname: str, parent_sym_id: str, in_class: bool = False) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    edges.append(
                        CodeEdge(
                            source_symbol_id=parent_sym_id,
                            edge_type="imports",
                            target_symbol_id=None,
                            target_name=alias.name,
                            resolution_status="unresolved",
                            commit_sha=commit_sha,
                            file_path=file_path,
                            line_no=stmt.lineno,
                            col_no=stmt.col_offset + 1,
                        )
                    )
            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                for alias in stmt.names:
                    tname = f"{mod}.{alias.name}" if mod else alias.name
                    edges.append(
                        CodeEdge(
                            source_symbol_id=parent_sym_id,
                            edge_type="imports",
                            target_symbol_id=None,
                            target_name=tname,
                            resolution_status="unresolved",
                            commit_sha=commit_sha,
                            file_path=file_path,
                            line_no=stmt.lineno,
                            col_no=stmt.col_offset + 1,
                        )
                    )
            elif isinstance(stmt, ast.ClassDef):
                cqname = f"{parent_qname}.{stmt.name}"
                csym_id = f"{repo_id}::{cqname}"
                bases = [_expr_name(b) for b in stmt.bases if _expr_name(b)]
                sig = f"class {stmt.name}({', '.join(bases)})" if bases else f"class {stmt.name}"
                symbols.append(
                    CodeSymbol(
                        symbol_id=csym_id,
                        doc_id=doc_id,
                        repo_id=repo_id,
                        commit_sha=commit_sha,
                        file_path=file_path,
                        lang="python",
                        kind="class",
                        name=stmt.name,
                        qualified_name=cqname,
                        signature=sig,
                        start_line=stmt.lineno,
                        end_line=stmt.end_lineno or stmt.lineno,
                    )
                )
                entities.append(stmt.name)
                for b in bases:
                    edges.append(
                        CodeEdge(
                            source_symbol_id=csym_id,
                            edge_type="extends",
                            target_symbol_id=None,
                            target_name=b,
                            resolution_status="unresolved",
                            commit_sha=commit_sha,
                            file_path=file_path,
                            line_no=stmt.lineno,
                            col_no=stmt.col_offset + 1,
                        )
                    )
                _visit_body(stmt.body, cqname, csym_id, in_class=True)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fqname = f"{parent_qname}.{stmt.name}"
                fsym_id = f"{repo_id}::{fqname}()"
                prefix = "async def" if isinstance(stmt, ast.AsyncFunctionDef) else "def"
                sig = f"{prefix} {stmt.name}({_format_args(stmt.args)})"
                symbols.append(
                    CodeSymbol(
                        symbol_id=fsym_id,
                        doc_id=doc_id,
                        repo_id=repo_id,
                        commit_sha=commit_sha,
                        file_path=file_path,
                        lang="python",
                        kind="method" if in_class else "function",
                        name=stmt.name,
                        qualified_name=fqname,
                        signature=sig,
                        start_line=stmt.lineno,
                        end_line=stmt.end_lineno or stmt.lineno,
                    )
                )
                entities.append(stmt.name)
                _visit_calls_and_configs(stmt, fsym_id)
            else:
                _visit_calls_and_configs(stmt, parent_sym_id)

    _visit_body(tree.body, mod_name, mod_sym_id, in_class=False)

    annotate_hints(symbols, text, "python")
    cls_count = sum(1 for s in symbols if s.kind == "class")
    fn_count = sum(1 for s in symbols if s.kind in ("function", "method"))
    summary = f"Python module {mod_name}: {cls_count} class(es), {fn_count} function(s)/method(s), {len(edges)} edge(s)."
    return ParsedUnit(
        sub_key=None,
        title=file_name,
        summary=clamp_summary(summary),
        content=text,
        content_hash=sha256_text(text),
        content_kind="code_source",
        tags=["code", "python"],
        entities=list(dict.fromkeys(entities)),
        symbols=symbols,
        edges=edges,
    )


class PythonCodeParser(TextBaseParser):
    """Parse Python source files into CodeSymbols and CodeEdges."""

    name = "code_python"
    supported_extensions = (".py",)
    extension_languages = {".py": "python"}

    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        return [
            _parse_python_text(
                raw_text,
                doc_id=context.doc_id,
                repo_id=context.source_id,
                commit_sha=context.commit_sha,
                file_path=context.rel_path or "module.py",
            )
        ]
