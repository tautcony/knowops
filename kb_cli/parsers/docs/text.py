"""Plain-text / Markdown / Config / Log parser."""

from __future__ import annotations

import re

from kb_cli.parsers.models import ParseResult

_H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_ERROR_CODE_RE = re.compile(r"\b[A-Z]{2,6}[-_][A-Z0-9_-]{2,}\b")
_CONFIG_KEY_RE = re.compile(r"(?m)^([A-Za-z0-9_.-]{3,})\s*[:=]")


def parse_plain_text(
    text: str,
    *,
    category: str,
    scenario: str,
    file_path: str,
) -> ParseResult:
    filename = file_path.rsplit("/", 1)[-1]
    h1_match = _H1_RE.search(text)
    title = h1_match.group(1).strip() if h1_match else filename
    title = title[:200] or filename

    # Build a clean summary (>= 10 chars, <= 600 chars)
    plain_lines = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("```")
    ]
    excerpt = " ".join(plain_lines)[:240].strip()
    if len(excerpt) < 10:
        summary = f"{category}/{scenario} 文档 {filename} 的标准化知识条目。"
    else:
        summary = excerpt[:580]

    entities: list[str] = []
    for m in _ERROR_CODE_RE.finditer(text):
        entities.append(m.group(0))
    if scenario in ("config_files", "env_vars"):
        for m in _CONFIG_KEY_RE.finditer(text):
            entities.append(m.group(1))

    tags = list(dict.fromkeys([category, scenario]))
    return ParseResult(
        title=title,
        summary=summary,
        tags=tags,
        entities=list(dict.fromkeys(entities[:50])),
    )
