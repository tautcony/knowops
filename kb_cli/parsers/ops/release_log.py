"""Release deployment log parser."""

from __future__ import annotations

import re
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.models import ParsedUnit, ParserContext

_ERROR_CODE_RE = re.compile(r"\b[A-Z]{2,6}[-_][A-Z0-9_-]{2,}\b")
_VERSION_RE = re.compile(r"\bv?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?\b")


class ReleaseLogParser(BaseParser):
    """Parse deployment logs (.log, .out, .txt, .md, .json, .yaml)."""

    name = "release_log"
    supported_extensions = (".log", ".out", ".err", ".txt", ".md", ".json", ".yaml", ".yml")
    extension_languages = {
        ".log": "text",
        ".out": "text",
        ".err": "text",
        ".txt": "text",
        ".json": "json",
        ".yaml": "yaml",
        ".yml": "yaml",
    }

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name
        versions = list(dict.fromkeys(_VERSION_RE.findall(raw_text)))
        errors = list(dict.fromkeys(_ERROR_CODE_RE.findall(raw_text)))
        entities = list(dict.fromkeys(versions + errors))[:30]

        has_failure = bool(re.search(r"\b(FAILED|ERROR|ROLLBACK)\b", raw_text, re.IGNORECASE))
        status_str = "异常/回滚" if has_failure else "正常/完成"

        md = "\n".join(
            [
                "## 1. 部署日志概览",
                "",
                f"- **所属分类**：`{context.category} / {context.scenario}`",
                f"- **源文件**：`{context.rel_path or raw_path.name}`",
                f"- **识别状态**：{status_str}",
                f"- **涉及版本**：{', '.join(f'`{v}`' for v in versions[:10]) or '未识别'}",
                "",
                "## 2. 脱敏部署日志",
                "",
                "```text",
                raw_text.rstrip(),
                "```",
                "",
            ]
        )
        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=clamp_summary(f"{title}: deploy log ({status_str}), versions={','.join(versions[:3]) or 'n/a'}"),
                content=md,
                content_hash=sha256_text(raw_text),
                content_kind="markdown",
                tags=[context.category, context.scenario, "release", "deploy"],
                entities=entities,
            )
        ]
