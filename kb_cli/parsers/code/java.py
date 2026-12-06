"""Java AST parser using tree-sitter-java for CodeGraph extraction."""

from __future__ import annotations

import re
from typing import Any

import tree_sitter
import tree_sitter_java

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.code.hints import annotate_hints
from kb_cli.parsers.code.sql import _extract_sql_edges
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext

_JAVA_LANGUAGE = tree_sitter.Language(tree_sitter_java.language())
_ERROR_CODE_RE = re.compile(r"\b[A-Z]{2,6}_[A-Z0-9_]{2,}\b")
_VALUE_EXPR_RE = re.compile(r"\$\{([A-Za-z0-9_.-]+)(?::[^}]*)?\}")
_JDBC_PROC_CALL_RE = re.compile(r"(?i)\{\s*(?:\?\s*=\s*)?call\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)")
_SQL_LITERAL_RE = re.compile(r"(?i)\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+[A-Za-z0-9_.$]+\s+SET|DELETE\s+FROM|MERGE\s+INTO)\b")
_PROC_ANN_RE = re.compile(r"""(?i)@Procedure\s*\(\s*(?:(?:value|procedureName)\s*=\s*)?"([^"]+)"\s*\)""")


def _node_text(node: tree_sitter.Node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_param_types(params_node: tree_sitter.Node | None, src: bytes) -> str:
    if params_node is None:
        return ""
    types: list[str] = []
    for child in params_node.children:
        if child.type in ("formal_parameter", "spread_parameter"):
            type_node = child.child_by_field_name("type")
            if type_node is not None:
                t = _node_text(type_node, src).strip()
                if child.type == "spread_parameter":
                    t += "..."
                types.append(t)
    return ",".join(types)


def _walk(node: tree_sitter.Node) -> list[tree_sitter.Node]:
    out = [node]
    for child in node.children:
        out.extend(_walk(child))
    return out


def _parse_java_text(
    text: str,
    *,
    doc_id: str,
    repo_id: str,
    commit_sha: str,
    file_path: str,
) -> ParsedUnit:
    src = text.encode("utf-8")
    parser = tree_sitter.Parser(_JAVA_LANGUAGE)
    tree = parser.parse(src)
    root = tree.root_node

    package_name = ""
    imports: list[tuple[str, int, int]] = []
    symbols: list[CodeSymbol] = []
    edges: list[CodeEdge] = []
    entities: list[str] = []

    for child in root.children:
        if child.type == "package_declaration":
            for sub in child.children:
                if sub.type in ("scoped_identifier", "identifier"):
                    package_name = _node_text(sub, src)
                    break
        elif child.type == "import_declaration":
            for sub in child.children:
                if sub.type in ("scoped_identifier", "identifier"):
                    imports.append((_node_text(sub, src), child.start_point[0] + 1, child.start_point[1]))
                    break

    def _visit_type_decl(type_node: tree_sitter.Node, outer_qname: str = "") -> str | None:
        name_node = type_node.child_by_field_name("name")
        if name_node is None:
            return None
        type_name = _node_text(name_node, src)
        if outer_qname:
            qname = f"{outer_qname}.{type_name}"
        elif package_name:
            qname = f"{package_name}.{type_name}"
        else:
            qname = type_name

        kind = "interface" if type_node.type == "interface_declaration" else "class"
        type_symbol_id = f"{repo_id}::{qname}()"
        symbols.append(
            CodeSymbol(
                symbol_id=type_symbol_id,
                doc_id=doc_id,
                repo_id=repo_id,
                commit_sha=commit_sha,
                file_path=file_path,
                lang="java",
                kind=kind,
                name=type_name,
                qualified_name=qname,
                signature=f"{type_name}()",
                start_line=type_node.start_point[0] + 1,
                end_line=type_node.end_point[0] + 1,
            )
        )
        entities.append(type_name)
        entities.append(qname)

        # Imports attached to top-level class
        if not outer_qname:
            for imp_name, lno, cno in imports:
                edges.append(
                    CodeEdge(
                        source_symbol_id=type_symbol_id,
                        edge_type="imports",
                        target_symbol_id=None,
                        target_name=imp_name,
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=lno,
                        col_no=cno,
                    )
                )

        # Inheritance
        super_node = type_node.child_by_field_name("superclass")
        if super_node is not None:
            for sub in super_node.children:
                if sub.type in ("type_identifier", "generic_type", "scoped_type_identifier"):
                    tname = _node_text(sub, src).split("<")[0].strip()
                    edges.append(
                        CodeEdge(
                            source_symbol_id=type_symbol_id,
                            edge_type="extends",
                            target_symbol_id=None,
                            target_name=tname,
                            resolution_status="unresolved",
                            commit_sha=commit_sha,
                            file_path=file_path,
                            line_no=sub.start_point[0] + 1,
                            col_no=sub.start_point[1],
                        )
                    )
        ifaces_node = type_node.child_by_field_name("interfaces")
        if ifaces_node is not None:
            for sub in _walk(ifaces_node):
                if sub.type in ("type_identifier", "scoped_type_identifier"):
                    tname = _node_text(sub, src)
                    edges.append(
                        CodeEdge(
                            source_symbol_id=type_symbol_id,
                            edge_type="implements" if kind == "class" else "extends",
                            target_symbol_id=None,
                            target_name=tname,
                            resolution_status="unresolved",
                            commit_sha=commit_sha,
                            file_path=file_path,
                            line_no=sub.start_point[0] + 1,
                            col_no=sub.start_point[1],
                        )
                    )

        # @Value annotations on fields/class
        for node in _walk(type_node):
            if node.type in ("annotation", "marker_annotation"):
                ann_text = _node_text(node, src)
                for m in _VALUE_EXPR_RE.finditer(ann_text):
                    cfg_key = m.group(1)
                    entities.append(cfg_key)
                    edges.append(
                        CodeEdge(
                            source_symbol_id=type_symbol_id,
                            edge_type="uses_config",
                            target_symbol_id=None,
                            target_name=cfg_key,
                            resolution_status="resolved",
                            commit_sha=commit_sha,
                            file_path=file_path,
                            line_no=node.start_point[0] + 1,
                            col_no=node.start_point[1],
                        )
                    )

        body = type_node.child_by_field_name("body")
        if body is not None:
            for member in body.children:
                if member.type in ("method_declaration", "constructor_declaration"):
                    m_name_node = member.child_by_field_name("name")
                    if m_name_node is None:
                        continue
                    m_name = _node_text(m_name_node, src)
                    params_node = member.child_by_field_name("parameters")
                    param_types = _extract_param_types(params_node, src)
                    m_qname = f"{qname}.{m_name}"
                    m_sig = f"{m_name}({param_types})"
                    m_sym_id = f"{repo_id}::{m_qname}({param_types})"
                    symbols.append(
                        CodeSymbol(
                            symbol_id=m_sym_id,
                            doc_id=doc_id,
                            repo_id=repo_id,
                            commit_sha=commit_sha,
                            file_path=file_path,
                            lang="java",
                            kind="method",
                            name=m_name,
                            qualified_name=m_qname,
                            signature=m_sig,
                            start_line=member.start_point[0] + 1,
                            end_line=member.end_point[0] + 1,
                        )
                    )
                    entities.append(m_name)

                    # Extract calls, config, JDBC/DAO SQL & PL/SQL procedure calls inside method
                    catalog_hint: str | None = None
                    for sub in _walk(member):
                        if sub.type in ("annotation", "marker_annotation"):
                            ann_text = _node_text(sub, src)
                            pm = _PROC_ANN_RE.search(ann_text)
                            if pm:
                                proc_target = pm.group(1).upper()
                                entities.append(proc_target)
                                edges.append(
                                    CodeEdge(
                                        source_symbol_id=m_sym_id,
                                        edge_type="calls",
                                        target_symbol_id=None,
                                        target_name=proc_target,
                                        resolution_status="unresolved",
                                        commit_sha=commit_sha,
                                        file_path=file_path,
                                        line_no=sub.start_point[0] + 1,
                                        col_no=sub.start_point[1],
                                    )
                                )
                        elif sub.type == "string_literal":
                            lit_val = _node_text(sub, src)
                            if len(lit_val) >= 2 and lit_val.startswith('"') and lit_val.endswith('"'):
                                lit_val = lit_val[1:-1]
                            lno = sub.start_point[0] + 1
                            cno = sub.start_point[1]
                            jpm = _JDBC_PROC_CALL_RE.search(lit_val)
                            if jpm:
                                proc_target = jpm.group(1).upper()
                                entities.append(proc_target)
                                edges.append(
                                    CodeEdge(
                                        source_symbol_id=m_sym_id,
                                        edge_type="calls",
                                        target_symbol_id=None,
                                        target_name=proc_target,
                                        resolution_status="unresolved",
                                        commit_sha=commit_sha,
                                        file_path=file_path,
                                        line_no=lno,
                                        col_no=cno,
                                    )
                                )
                            elif _SQL_LITERAL_RE.search(lit_val):
                                sql_edges, reads, writes = _extract_sql_edges(
                                    lit_val,
                                    source_symbol_id=m_sym_id,
                                    commit_sha=commit_sha,
                                    file_path=file_path,
                                    line_offset=lno - 1,
                                )
                                edges.extend(sql_edges)
                                entities.extend(reads)
                                entities.extend(writes)
                        elif sub.type == "method_invocation":
                            inv_name_node = sub.child_by_field_name("name")
                            if inv_name_node is None:
                                continue
                            inv_name = _node_text(inv_name_node, src)
                            obj_node = sub.child_by_field_name("object")
                            obj_text = _node_text(obj_node, src) if obj_node is not None else ""
                            target_call = f"{obj_text}.{inv_name}" if obj_text else inv_name
                            lno = sub.start_point[0] + 1
                            cno = sub.start_point[1]
                            if inv_name in ("withCatalogName", "withProcedureName"):
                                args_node = sub.child_by_field_name("arguments")
                                if args_node is not None:
                                    for arg in args_node.children:
                                        if arg.type == "string_literal":
                                            val = _node_text(arg, src).strip('"').upper()
                                            if inv_name == "withCatalogName":
                                                catalog_hint = val
                                            elif val:
                                                proc_target = f"{catalog_hint}.{val}" if catalog_hint else val
                                                entities.append(proc_target)
                                                edges.append(
                                                    CodeEdge(
                                                        source_symbol_id=m_sym_id,
                                                        edge_type="calls",
                                                        target_symbol_id=None,
                                                        target_name=proc_target,
                                                        resolution_status="unresolved",
                                                        commit_sha=commit_sha,
                                                        file_path=file_path,
                                                        line_no=lno,
                                                        col_no=cno,
                                                    )
                                                )
                            edges.append(
                                CodeEdge(
                                    source_symbol_id=m_sym_id,
                                    edge_type="calls",
                                    target_symbol_id=None,
                                    target_name=target_call,
                                    resolution_status="unresolved",
                                    commit_sha=commit_sha,
                                    file_path=file_path,
                                    line_no=lno,
                                    col_no=cno,
                                )
                            )
                            # Config access detection: System.getenv("KEY") / getProperty("KEY")
                            if (obj_text == "System" and inv_name == "getenv") or inv_name == "getProperty":
                                args_node = sub.child_by_field_name("arguments")
                                if args_node is not None:
                                    for arg in args_node.children:
                                        if arg.type == "string_literal":
                                            key = _node_text(arg, src).strip('"')
                                            if key:
                                                entities.append(key)
                                                edges.append(
                                                    CodeEdge(
                                                        source_symbol_id=m_sym_id,
                                                        edge_type="uses_config",
                                                        target_symbol_id=None,
                                                        target_name=key,
                                                        resolution_status="resolved",
                                                        commit_sha=commit_sha,
                                                        file_path=file_path,
                                                        line_no=lno,
                                                        col_no=cno,
                                                    )
                                                )
                elif member.type in ("class_declaration", "interface_declaration"):
                    _visit_type_decl(member, qname)
        return type_name

    primary_name: str | None = None
    for child in root.children:
        if child.type in ("class_declaration", "interface_declaration"):
            tname = _visit_type_decl(child)
            if primary_name is None:
                primary_name = tname

    for m in _ERROR_CODE_RE.finditer(text):
        entities.append(m.group(0))

    title = primary_name or file_path.rsplit("/", 1)[-1]
    summary = f"Java 源码文件 {file_path}，包含 {len(symbols)} 个符号与 {len(edges)} 条静态依赖边。"
    dedup_entities = list(dict.fromkeys(e for e in entities if e))

    annotate_hints(symbols, text, "java")
    return ParsedUnit(
        sub_key=None,
        title=title,
        summary=clamp_summary(summary),
        content=text,
        content_hash=sha256_text(text),
        content_kind="code_source",
        tags=["java", "code"],
        entities=dedup_entities,
        symbols=symbols,
        edges=edges,
    )


class JavaCodeParser(TextBaseParser):
    """Parse Java source files into CodeSymbols and CodeEdges."""

    name = "code_java"
    supported_extensions = (".java",)
    extension_languages = {".java": "java"}

    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        return [
            _parse_java_text(
                raw_text,
                doc_id=context.doc_id,
                repo_id=context.source_id,
                commit_sha=context.commit_sha,
                file_path=context.rel_path or "Source.java",
            )
        ]
