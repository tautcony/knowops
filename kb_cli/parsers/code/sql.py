"""SQL parser using sqlglot for table symbols and reads_table/writes_table edges."""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParsedUnit, ParserContext

_WRITE_TYPES = (exp.Insert, exp.Update, exp.Delete, exp.Merge)


def _table_name(tbl: exp.Table) -> str:
    parts = [p for p in (tbl.catalog, tbl.db, tbl.name) if p]
    return ".".join(parts) if parts else tbl.name


def _extract_sql_edges(
    sql_text: str,
    *,
    source_symbol_id: str,
    commit_sha: str,
    file_path: str,
    line_offset: int = 0,
    dialect: str | None = None,
) -> tuple[list[CodeEdge], list[str], list[str]]:
    """Parse SQL statements and return (edges, read_tables, write_tables)."""
    edges: list[CodeEdge] = []
    reads: list[str] = []
    writes: list[str] = []

    try:
        statements = sqlglot.parse(sql_text, read=dialect)
    except Exception:
        statements = []

    if statements:
        for idx, stmt in enumerate(statements):
            if stmt is None:
                continue
            lno = line_offset + idx + 1
            write_target: str | None = None
            if isinstance(stmt, _WRITE_TYPES):
                tbl = stmt.find(exp.Table)
                if tbl is not None:
                    tname = _table_name(tbl)
                    if tname:
                        write_target = tname
                        writes.append(tname)
                        edges.append(
                            CodeEdge(
                                source_symbol_id=source_symbol_id,
                                edge_type="writes_table",
                                target_symbol_id=None,
                                target_name=tname,
                                resolution_status="unresolved",
                                commit_sha=commit_sha,
                                file_path=file_path,
                                line_no=lno,
                                col_no=0,
                            )
                        )
            for tbl in stmt.find_all(exp.Table):
                tname = _table_name(tbl)
                if not tname or tname == write_target:
                    continue
                reads.append(tname)
                edges.append(
                    CodeEdge(
                        source_symbol_id=source_symbol_id,
                        edge_type="reads_table",
                        target_symbol_id=None,
                        target_name=tname,
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=lno,
                        col_no=0,
                    )
                )
    else:
        # Regex fallback for dialect-specific SQL
        for lno_idx, line in enumerate(sql_text.splitlines(), start=1):
            lno = line_offset + lno_idx
            for m in re.finditer(r"(?i)\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+([A-Za-z0-9_.$]+)", line):
                tname = m.group(1)
                writes.append(tname)
                edges.append(
                    CodeEdge(
                        source_symbol_id=source_symbol_id,
                        edge_type="writes_table",
                        target_symbol_id=None,
                        target_name=tname,
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=lno,
                        col_no=m.start(1),
                    )
                )
            for m in re.finditer(r"(?i)\b(?:FROM|JOIN)\s+([A-Za-z0-9_.$]+)", line):
                tname = m.group(1)
                if tname.upper() in ("DUAL", "SELECT", "("):
                    continue
                reads.append(tname)
                edges.append(
                    CodeEdge(
                        source_symbol_id=source_symbol_id,
                        edge_type="reads_table",
                        target_symbol_id=None,
                        target_name=tname,
                        resolution_status="unresolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=lno,
                        col_no=m.start(1),
                    )
                )

    return edges, reads, writes


def _parse_sql_text(
    text: str,
    *,
    doc_id: str,
    repo_id: str,
    commit_sha: str,
    file_path: str,
) -> ParsedUnit:
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    script_sym_id = f"{repo_id}::{file_path}()"
    symbols: list[CodeSymbol] = [
        CodeSymbol(
            symbol_id=script_sym_id,
            doc_id=doc_id,
            repo_id=repo_id,
            commit_sha=commit_sha,
            file_path=file_path,
            lang="sql",
            kind="script",
            name=file_path.rsplit("/", 1)[-1],
            qualified_name=file_path,
            signature=None,
            start_line=1,
            end_line=total_lines,
        )
    ]
    entities: list[str] = []

    for idx, line in enumerate(lines, start=1):
        m = re.match(r"(?i)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_.$]+)", line)
        if m:
            tname = m.group(1)
            entities.append(tname)
            symbols.append(
                CodeSymbol(
                    symbol_id=f"{repo_id}::{tname}()",
                    doc_id=doc_id,
                    repo_id=repo_id,
                    commit_sha=commit_sha,
                    file_path=file_path,
                    lang="sql",
                    kind="table",
                    name=tname.split(".")[-1],
                    qualified_name=tname,
                    signature=None,
                    start_line=idx,
                    end_line=idx,
                )
            )

    edges, reads, writes = _extract_sql_edges(
        text,
        source_symbol_id=script_sym_id,
        commit_sha=commit_sha,
        file_path=file_path,
    )
    entities.extend(reads)
    entities.extend(writes)

    title = file_path.rsplit("/", 1)[-1]
    summary = f"SQL 脚本 {file_path}，包含 {len(symbols)} 个符号与 {len(edges)} 条表读写关系。"
    return ParsedUnit(
        sub_key=None,
        title=title,
        summary=clamp_summary(summary),
        content=text,
        content_hash=sha256_text(text),
        content_kind="code_source",
        tags=["sql", "code"],
        entities=list(dict.fromkeys(entities)),
        symbols=symbols,
        edges=edges,
    )


class SqlCodeParser(TextBaseParser):
    """Parse SQL scripts into CodeSymbols and table read/write CodeEdges."""

    name = "code_sql"
    supported_extensions = (".sql",)
    extension_languages = {".sql": "sql"}

    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        return [
            _parse_sql_text(
                raw_text,
                doc_id=context.doc_id,
                repo_id=context.source_id,
                commit_sha=context.commit_sha,
                file_path=context.rel_path or "script.sql",
            )
        ]
