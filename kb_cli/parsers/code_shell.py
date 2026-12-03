"""Shell script parser for CodeGraph symbol, call, and env/config extraction."""

from __future__ import annotations

import re

from kb_cli.parsers.models import CodeEdge, CodeSymbol, ParseResult

_FUNC_DEF_RE = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*\{?|^\s*function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{?")
_ENV_VAR_RE = re.compile(r"\$\{?([A-Z][A-Z0-9_]{2,})\}?")
_SCRIPT_CALL_RE = re.compile(r"(?:^|[;&|]\s*|\s)(?:sh|bash|source|\.)\s+([^\s;|&]+)")
_EXEC_SCRIPT_RE = re.compile(r"(?:^|[;&|]\s*)([A-Za-z0-9_./-]+\.sh)\b")


def parse_shell(
    text: str,
    *,
    doc_id: str,
    repo_id: str,
    commit_sha: str,
    file_path: str,
) -> ParseResult:
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    script_name = file_path.rsplit("/", 1)[-1]
    script_sym_id = f"{repo_id}::{file_path}()"
    symbols: list[CodeSymbol] = [
        CodeSymbol(
            symbol_id=script_sym_id,
            doc_id=doc_id,
            repo_id=repo_id,
            commit_sha=commit_sha,
            file_path=file_path,
            lang="shell",
            kind="script",
            name=script_name,
            qualified_name=file_path,
            signature=None,
            start_line=1,
            end_line=total_lines,
        )
    ]
    edges: list[CodeEdge] = []
    entities: list[str] = [script_name]
    defined_funcs: list[str] = []

    current_sym_id = script_sym_id
    brace_depth = 0
    in_func = False
    func_start = 1
    func_name = ""

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue

        fm = _FUNC_DEF_RE.match(line)
        if fm and not in_func:
            fn = fm.group(1) or fm.group(2)
            if fn:
                defined_funcs.append(fn)
                func_name = fn
                func_start = idx
                in_func = True
                brace_depth = line.count("{") - line.count("}")
                current_sym_id = f"{repo_id}::{file_path}::{fn}()"
                if brace_depth <= 0 and "}" in line:
                    symbols.append(
                        CodeSymbol(
                            symbol_id=current_sym_id,
                            doc_id=doc_id,
                            repo_id=repo_id,
                            commit_sha=commit_sha,
                            file_path=file_path,
                            lang="shell",
                            kind="function",
                            name=fn,
                            qualified_name=f"{file_path}::{fn}",
                            signature=f"{fn}()",
                            start_line=func_start,
                            end_line=idx,
                        )
                    )
                    in_func = False
                    current_sym_id = script_sym_id
                continue

        if in_func:
            brace_depth += line.count("{") - line.count("}")
            if brace_depth <= 0:
                symbols.append(
                    CodeSymbol(
                        symbol_id=current_sym_id,
                        doc_id=doc_id,
                        repo_id=repo_id,
                        commit_sha=commit_sha,
                        file_path=file_path,
                        lang="shell",
                        kind="function",
                        name=func_name,
                        qualified_name=f"{file_path}::{func_name}",
                        signature=f"{func_name}()",
                        start_line=func_start,
                        end_line=idx,
                    )
                )
                in_func = False
                current_sym_id = script_sym_id

        # Env/config var references
        for vm in _ENV_VAR_RE.finditer(line):
            var_name = vm.group(1)
            entities.append(var_name)
            edges.append(
                CodeEdge(
                    source_symbol_id=current_sym_id,
                    edge_type="uses_config",
                    target_symbol_id=None,
                    target_name=var_name,
                    resolution_status="resolved",
                    commit_sha=commit_sha,
                    file_path=file_path,
                    line_no=idx,
                    col_no=vm.start(1),
                )
            )

        # Script calls
        for sm in _SCRIPT_CALL_RE.finditer(line):
            target = sm.group(1).strip("\"'")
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
                    col_no=sm.start(1),
                )
            )
        for em in _EXEC_SCRIPT_RE.finditer(line):
            target = em.group(1)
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
                    col_no=em.start(1),
                )
            )
        # Calls to defined functions in the same script
        for fn in defined_funcs:
            if re.search(rf"(?:^|[;&|]\s*)\b{re.escape(fn)}\b", stripped):
                edges.append(
                    CodeEdge(
                        source_symbol_id=current_sym_id,
                        edge_type="calls",
                        target_symbol_id=f"{repo_id}::{file_path}::{fn}()",
                        target_name=fn,
                        resolution_status="resolved",
                        commit_sha=commit_sha,
                        file_path=file_path,
                        line_no=idx,
                        col_no=0,
                    )
                )

    summary = f"Shell 脚本 {file_path}，包含 {len(symbols)} 个符号与 {len(edges)} 条调用/配置引用边。"
    return ParseResult(
        title=script_name,
        summary=summary,
        tags=["shell", "code"],
        entities=list(dict.fromkeys(entities)),
        symbols=symbols,
        edges=edges,
    )
