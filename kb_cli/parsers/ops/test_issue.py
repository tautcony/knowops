"""Defect, drill, and production issue parser."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.core.redact import redact_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.docs.table import _rows_to_markdown
from kb_cli.parsers.models import ParsedUnit, ParserContext

_ISSUE_ENTITY_RE = re.compile(r"\b(?:[A-Z]{2,6}[-_][A-Z0-9_-]{2,}|BUG[-_]\d+|INC[-_]\d+)\b")


class TestIssueParser(BaseParser):
    """Parse defect / drill / production issue reports (.md, .txt, .json, .csv, .xlsx, .log)."""

    name = "test_issue"
    supported_extensions = (".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".xlsx", ".log")

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        ext = raw_path.suffix.lower()
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name

        if ext == ".xlsx":
            import openpyxl

            wb = openpyxl.load_workbook(str(raw_path), read_only=True, data_only=True)
            try:
                parts: list[str] = []
                for sname in wb.sheetnames:
                    ws = wb[sname]
                    rows = [[str(c if c is not None else "") for c in r] for r in ws.iter_rows(values_only=True)]
                    md_tbl = _rows_to_markdown(rows)
                    if md_tbl:
                        parts.append(f"### {sname}\n\n{md_tbl}")
                raw_text = "\n\n".join(parts)
            finally:
                wb.close()
        elif ext == ".csv":
            txt = raw_path.read_text(encoding="utf-8", errors="replace")
            rows = list(csv.reader(txt.splitlines()))
            raw_text = _rows_to_markdown(rows) or txt
        else:
            raw_text = raw_path.read_text(encoding="utf-8", errors="replace")

        redacted, redactions = redact_text(raw_text)
        for line in redacted.splitlines():
            m = re.match(r"^#\s+(.+)$", line.strip())
            if m:
                title = m.group(1).strip()
                break

        entities = list(dict.fromkeys(_ISSUE_ENTITY_RE.findall(redacted)))[:40]
        if ext == ".md":
            body = redacted
        elif ext == ".json":
            try:
                loaded = json.loads(redacted)
                body = f"## 1. 问题记录\n\n```json\n{json.dumps(loaded, ensure_ascii=False, indent=2)}\n```\n"
            except Exception:
                body = f"## 1. 问题记录\n\n```text\n{redacted.rstrip()}\n```\n"
        elif ext in (".xlsx", ".csv"):
            body = f"## 1. 问题明细\n\n{redacted}\n"
        else:
            body = f"## 1. 问题记录\n\n```text\n{redacted.rstrip()}\n```\n"

        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=clamp_summary(redacted[:240], fallback=f"Issue report {raw_path.name}"),
                markdown_body=body,
                content_hash=sha256_text(raw_text),
                tags=[context.category, context.scenario, "issue"],
                entities=entities,
                extra={"redacted_count": redactions},
            )
        ]
