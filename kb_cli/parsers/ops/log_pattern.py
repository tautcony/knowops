"""Log pattern parser for online/batch logs (.log, .out, .err, .txt, .md)."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.core.redact import redact_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.models import ParsedUnit, ParserContext

_ERROR_CODE_RE = re.compile(r"\b[A-Z]{2,6}[-_][A-Z0-9_-]{2,}\b")
_LEVEL_RE = re.compile(r"\b(FATAL|ERROR|WARN|WARNING|INFO)\b")
_EXCEPTION_RE = re.compile(r"\b([A-Za-z0-9_$.]+(?:Exception|Error))\b")


class LogPatternParser(BaseParser):
    """Extract log levels, error codes, exceptions, and redacted snippets."""

    name = "log_pattern"
    supported_extensions = (".log", ".out", ".err", ".txt", ".md")

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        redacted, redactions = redact_text(raw_text)
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name
        lines = redacted.splitlines()

        level_counts: Counter[str] = Counter()
        error_lines: list[str] = []
        for ln in lines:
            m = _LEVEL_RE.search(ln)
            if m:
                lvl = m.group(1)
                level_counts[lvl] += 1
                if lvl in ("FATAL", "ERROR", "WARN", "WARNING") and len(error_lines) < 30:
                    error_lines.append(ln)

        error_codes = list(dict.fromkeys(_ERROR_CODE_RE.findall(redacted)))
        exceptions = list(dict.fromkeys(_EXCEPTION_RE.findall(redacted)))
        entities = list(dict.fromkeys(error_codes + exceptions))[:40]

        md_lines = [
            "## 1. 日志概览",
            "",
            f"- **所属分类**：`{context.category} / {context.scenario}`",
            f"- **源文件**：`{context.rel_path or raw_path.name}`",
            f"- **总行数**：{len(lines)}",
            f"- **级别统计**：{', '.join(f'{k}={v}' for k, v in level_counts.items()) or '未检测到标准级别标签'}",
            f"- **识别错误码**：{', '.join(f'`{c}`' for c in error_codes[:15]) or '无'}",
            "",
            "## 2. 关键异常与日志片段",
            "",
            "```text",
            "\n".join(error_lines if error_lines else lines[:60]).rstrip(),
            "```",
            "",
        ]
        summary = clamp_summary(
            f"{title}: {len(lines)} lines, errors={level_counts.get('ERROR', 0) + level_counts.get('FATAL', 0)}, codes={','.join(error_codes[:5]) or 'none'}"
        )
        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=summary,
                markdown_body="\n".join(md_lines),
                content_hash=sha256_text(raw_text),
                tags=[context.category, context.scenario, "log"],
                entities=entities,
                extra={"redacted_count": redactions},
            )
        ]
