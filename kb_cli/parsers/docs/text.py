"""Plain-text / Markdown / Config / Log parser."""

from __future__ import annotations

import re

from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import TextBaseParser, clamp_summary
from kb_cli.parsers.models import ParsedUnit, ParserContext

_H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_ERROR_CODE_RE = re.compile(r"\b[A-Z]{2,6}[-_][A-Z0-9_-]{2,}\b")
_CONFIG_KEY_RE = re.compile(r"(?m)^([A-Za-z0-9_.-]{3,})\s*[:=]")


class PlainTextParser(TextBaseParser):
    """Parse plain-text, Markdown, config, and log documents."""

    name = "text"
    supported_extensions = (".md", ".txt")
    extension_languages = {".md": "markdown", ".txt": "text"}

    def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
        file_path = context.rel_path or "document.txt"
        filename = file_path.rsplit("/", 1)[-1]
        h1_match = _H1_RE.search(raw_text)
        title = h1_match.group(1).strip() if h1_match else filename
        title = title[:200] or filename

        plain_lines = [
            ln.strip()
            for ln in raw_text.splitlines()
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("```")
        ]
        excerpt = " ".join(plain_lines)[:240].strip()
        if len(excerpt) < 10:
            summary = f"{context.category}/{context.scenario} 文档 {filename} 的标准化知识条目。"
        else:
            summary = excerpt[:580]

        entities: list[str] = []
        for m in _ERROR_CODE_RE.finditer(raw_text):
            entities.append(m.group(0))
        if context.scenario in ("config_files", "env_vars"):
            for m in _CONFIG_KEY_RE.finditer(raw_text):
                entities.append(m.group(1))

        tags = list(dict.fromkeys([context.category, context.scenario]))
        content_kind = "markdown" if Path(file_path).suffix.lower() == ".md" else "plain_text"
        return [
            ParsedUnit(
                sub_key=None,
                title=title,
                summary=clamp_summary(summary),
                content=raw_text,
                content_hash=sha256_text(raw_text),
                content_kind=content_kind,
                tags=tags,
                entities=list(dict.fromkeys(entities[:50])),
            )
        ]
