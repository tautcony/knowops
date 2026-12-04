"""Language-specific route/CLI hint extraction used for symbol-level tagging.

Hints are advisory: `kb_cli.core.search.index` turns them into `symbol_tags`. They are
derived deterministically from the parsed text and the symbol's line range so parsers
do not need to thread annotation state through tree-sitter traversal.
"""

from __future__ import annotations

from typing import Any, Iterable

_JAVA_ROUTE_ANN = (
    "@RestController",
    "@Controller",
    "@RequestMapping",
    "@GetMapping",
    "@PostMapping",
    "@PutMapping",
    "@DeleteMapping",
    "@PatchMapping",
)
_PY_ROUTE_DECORATORS = (
    "@app.route",
    "@app.get",
    "@app.post",
    "@app.put",
    "@app.delete",
    "@router.get",
    "@router.post",
    "@router.put",
    "@router.delete",
    "@blueprint.route",
)
_JS_ROUTE_CALLS = (".get(", ".post(", ".put(", ".delete(", ".patch(", ".use(", ".route(")
_OPS_COMMANDS = ("kubectl", "helm", "systemctl", "docker", "sqlplus", "ansible-playbook", "kubectl")
_ROUTE_VALUE_RE = r"""["']([^"']{1,200})["']"""


def _lines_for(symbol: Any, lines: list[str], *, before: int = 0, after: int = 12) -> list[str]:
    start = max(0, int(getattr(symbol, "start_line", 1)) - 1 - before)
    end = min(len(lines), int(getattr(symbol, "end_line", start + 1)) + after)
    return lines[start:end]


def _add_tags(symbol: Any, tags: Iterable[str]) -> None:
    hints = getattr(symbol, "hints", None)
    if not isinstance(hints, dict):
        hints = {}
        symbol.hints = hints
    existing = list(hints.get("tags") or [])
    for tag in tags:
        if tag not in existing:
            existing.append(tag)
    if existing:
        hints["tags"] = existing


def _add_route(symbol: Any, route: str) -> None:
    hints = getattr(symbol, "hints", None)
    if not isinstance(hints, dict):
        hints = {}
        symbol.hints = hints
    routes = list(hints.get("routes") or [])
    if route and route not in routes:
        routes.append(route)
    if routes:
        hints["routes"] = routes


def annotate_java(symbols: Iterable[Any], text: str) -> None:
    import re

    lines = text.splitlines()
    for sym in symbols:
        window = "\n".join(_lines_for(sym, lines, before=6))
        if not any(ann in window for ann in _JAVA_ROUTE_ANN):
            continue
        _add_tags(sym, ["req:interface_contract"])
        for value in re.findall(r'@(?:Request|Get|Post|Put|Delete|Patch)Mapping\s*\(\s*(?:value\s*=\s*)?' + _ROUTE_VALUE_RE, window):
            _add_route(sym, value)


def annotate_python(symbols: Iterable[Any], text: str) -> None:
    lines = text.splitlines()
    for sym in symbols:
        if getattr(sym, "kind", "") == "module":
            continue
        window = "\n".join(_lines_for(sym, lines, before=8, after=2))
        hits = [dec for dec in _PY_ROUTE_DECORATORS if dec in window]
        if not hits:
            continue
        _add_tags(sym, ["req:interface_contract"])
        import re

        for value in re.findall(_ROUTE_VALUE_RE, window):
            if value.startswith("/"):
                _add_route(sym, value)


def annotate_js_ts(symbols: Iterable[Any], text: str) -> None:
    import re

    lines = text.splitlines()
    for sym in symbols:
        if getattr(sym, "kind", "") == "module":
            continue
        window = "\n".join(_lines_for(sym, lines, before=2, after=6))
        if not any(call in window for call in _JS_ROUTE_CALLS):
            continue
        if not any(verb in window for verb in ("app", "router", "server", "fastify", "express")):
            continue
        _add_tags(sym, ["req:interface_contract"])
        for value in re.findall(_ROUTE_VALUE_RE, window):
            if value.startswith("/"):
                _add_route(sym, value)


def annotate_shell(symbols: Iterable[Any], text: str) -> None:
    lowered = text.lower()
    if not any(cmd in lowered for cmd in _OPS_COMMANDS):
        return
    for sym in symbols:
        _add_tags(sym, ["role:ops", "ops:deploy"])


def annotate_hints(symbols: Iterable[Any], text: str, lang: str) -> None:
    """Attach hints for the given language (no-op for unknown languages)."""
    lang_key = (lang or "").lower()
    if lang_key == "java":
        annotate_java(symbols, text)
    elif lang_key == "python":
        annotate_python(symbols, text)
    elif lang_key in ("js", "ts", "js_ts", "javascript", "typescript"):
        annotate_js_ts(symbols, text)
    elif lang_key in ("shell", "bash"):
        annotate_shell(symbols, text)
