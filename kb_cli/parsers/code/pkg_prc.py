"""PL/SQL Package/Procedure/Function parser (Oracle PKG/PRC) for CodeGraph."""

from __future__ import annotations

import re

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.code.sql import _extract_sql_edges
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext

_PKG_RE = re.compile(
    r"(?im)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?PACKAGE\s+(?:BODY\s+)?([A-Za-z0-9_.$]+)"
)
_PROC_RE = re.compile(
    r"(?im)^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?(PROCEDURE|FUNCTION)\s+([A-Za-z0-9_.$]+)\s*(?:\(([^)]*)\))?"
)
_CALL_STMT_RE = re.compile(
    r"(?im)^\s*(?:CALL\s+)?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)\s*(?:\([^;]*\))?\s*;"
)
_SQL_KEYWORDS = {
    "COMMIT",
    "ROLLBACK",
    "RETURN",
    "RAISE",
    "NULL",
    "EXIT",
    "CONTINUE",
    "END",
    "BEGIN",
    "EXCEPTION",
    "IF",
    "ELSE",
    "ELSIF",
    "LOOP",
}


def _parse_plsql_param_types(raw_params: str | None) -> str:
    if not raw_params or not raw_params.strip():
        return ""
    types: list[str] = []
    for part in raw_params.split(","):
        tokens = part.strip().split()
        if len(tokens) >= 2:
            # e.g. p_date IN DATE -> DATE
            t = tokens[-1]
            if len(tokens) >= 3 and tokens[-2].upper() in ("IN", "OUT", "INOUT"):
                t = tokens[-1]
            types.append(t.upper())
        elif tokens:
            types.append(tokens[0].upper())
    return ",".join(types)


def _parse_pkg_prc_text(
    text: str,
    *,
    doc_id: str,
    repo_id: str,
    commit_sha: str,
    file_path: str,
) -> ParsedUnit:
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    symbols: list[CodeSymbol] = []
    edges: list[CodeEdge] = []
    entities: list[str] = []

    pkg_name: str | None = None
    pkg_symbol_id: str | None = None
    for idx, line in enumerate(lines, start=1):
        m = _PKG_RE.match(line)
        if m:
            pkg_name = m.group(1).upper()
            pkg_symbol_id = f"{repo_id}::{pkg_name}()"
            symbols.append(
                CodeSymbol(
                    symbol_id=pkg_symbol_id,
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang="plsql",
                    kind="package",
                    name=pkg_name.split(".")[-1],
                    qualified_name=pkg_name,
                    signature=f"{pkg_name}()",
                    start_line=idx,
                    end_line=total_lines,
                )
            )
            entities.append(pkg_name)
            break

    # Find procedure/function definitions
    proc_starts: list[tuple[int, str, str, str]] = []
    for idx, line in enumerate(lines, start=1):
        m = _PROC_RE.match(line)
        if m:
            kind = m.group(1).lower()
            name = m.group(2).upper()
            param_types = _parse_plsql_param_types(m.group(3))
            proc_starts.append((idx, kind, name, param_types))

    if not proc_starts and pkg_symbol_id is None:
        fallback_name = file_path.rsplit("/", 1)[-1]
        pkg_symbol_id = f"{repo_id}::{file_path}()"
        symbols.append(
            CodeSymbol(
                symbol_id=pkg_symbol_id,
                doc_id=doc_id,
                repo_id=repo_id,
                commit_sha=commit_sha,
                file_path=file_path,
                lang="plsql",
                kind="script",
                name=fallback_name,
                qualified_name=file_path,
                signature=None,
                start_line=1,
                end_line=total_lines,
            )
        )

    for i, (start_line, kind, name, param_types) in enumerate(proc_starts):
        end_line = proc_starts[i + 1][0] - 1 if i + 1 < len(proc_starts) else total_lines
        qname = f"{pkg_name}.{name}" if pkg_name and "." not in name else name
        sym_id = f"{repo_id}::{qname}({param_types})"
        symbols.append(
            CodeSymbol(
                symbol_id=sym_id,
                doc_id=doc_id,
                repo_id=repo_id,
                commit_sha=commit_sha,
                file_path=file_path,
                lang="plsql",
                kind=kind,
                name=name.split(".")[-1],
                qualified_name=qname,
                signature=f"{qname}({param_types})",
                start_line=start_line,
                end_line=end_line,
            )
        )
        entities.append(qname)

        block_text = "\n".join(lines[start_line - 1 : end_line])
        sql_edges, reads, writes = _extract_sql_edges(
            block_text,
            source_symbol_id=sym_id,
            commit_sha=commit_sha,
            file_path=file_path,
            line_offset=start_line - 1,
            dialect="oracle",
        )
        edges.extend(sql_edges)
        entities.extend(reads)
        entities.extend(writes)

        # Extract procedure calls and SYS_CONTEXT config usage
        for rel_lno, line in enumerate(lines[start_line - 1 : end_line], start=start_line):
            for cm in _CALL_STMT_RE.finditer(line):
                callee = cm.group(1).upper()
                if callee.split(".")[0] in _SQL_KEYWORDS:
                    continue
                if callee == name or callee == qname:
                    continue
                edges.append(
                    CodeEdge(
                        source_symbol_id=sym_id,
                        edge_type="calls",
                        target_symbol_id=None,
                        target_name=callee,
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=rel_lno,
                        col_no=cm.start(1),
                    )
                )
            for cfg_m in re.finditer(r"(?i)SYS_CONTEXT\s*\(\s*'[^']+'\s*,\s*'([^']+)'\s*\)", line):
                cfg_key = cfg_m.group(1)
                entities.append(cfg_key)
                edges.append(
                    CodeEdge(
                        source_symbol_id=sym_id,
                        edge_type="uses_config",
                        target_symbol_id=None,
                        target_name=cfg_key,
                        resolution_status="resolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=rel_lno,
                        col_no=cfg_m.start(1),
                    )
                )

    if not proc_starts and pkg_symbol_id is not None:
        sql_edges, reads, writes = _extract_sql_edges(
            text,
            source_symbol_id=pkg_symbol_id,
            commit_sha=commit_sha,
            file_path=file_path,
            dialect="oracle",
        )
        edges.extend(sql_edges)
        entities.extend(reads)
        entities.extend(writes)

    title = pkg_name or (proc_starts[0][2] if proc_starts else file_path.rsplit("/", 1)[-1])
    summary = f"PL/SQL 存储过程/包 {file_path}，包含 {len(symbols)} 个符号与 {len(edges)} 条依赖边。"
    return ParsedUnit(
        sub_key=None,
        title=title,
        summary=clamp_summary(summary),
        content=text,
        content_hash=sha256_text(text),
        content_kind="code_source",
        tags=["plsql", "db_pkg_prc", "code"],
        entities=list(dict.fromkeys(entities)),
        symbols=symbols,
        edges=edges,
    )


class PkgPrcCodeParser(TextBaseParser):
    """Parse PL/SQL package/procedure files into CodeSymbols and CodeEdges."""

    name = "code_pkg_prc"
    supported_extensions = (".pkg", ".prc", ".sql")
    extension_languages = {".pkg": "plsql", ".prc": "plsql", ".sql": "plsql"}

    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        return [
            _parse_pkg_prc_text(
                raw_text,
                doc_id=context.doc_id,
                repo_id=context.source_id,
                commit_sha=context.commit_sha,
                file_path=context.rel_path or "package.pkg",
            )
        ]
