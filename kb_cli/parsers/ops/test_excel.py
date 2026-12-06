"""Test case spreadsheet parser (.xlsx/.xlsm/.csv) with multi-sheet splitting."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.common import rows_to_markdown, slugify_unit_key
from kb_cli.parsers.models import ParsedUnit, ParserContext

_CASE_ID_RE = re.compile(r"\b(?:TC|CASE|TEST)[-_][A-Z0-9_-]+\b", re.IGNORECASE)


class TestExcelParser(BaseParser):
    """Parse standard test case Excel/CSV workbooks."""

    name = "test_excel"
    supported_extensions = (".xlsx", ".xlsm", ".csv", ".md", ".txt")
    extension_languages = {".csv": "csv"}

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        ext = raw_path.suffix.lower()
        base_title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name

        if ext in (".md", ".txt"):
            raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
            return [
                ParsedUnit(
                    sub_key=None,
                    title=base_title[:180],
                    summary=clamp_summary(raw_text[:240], fallback=f"Test cases {raw_path.name}"),
                    content=raw_text,
                    content_hash=sha256_text(raw_text),
                    content_kind="markdown",
                    tags=[context.category, context.scenario, "test"],
                    entities=list(dict.fromkeys(_CASE_ID_RE.findall(raw_text)))[:30],
                )
            ]

        if ext == ".csv":
            raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
            rows = list(csv.reader(raw_text.splitlines()))
            md_tbl = rows_to_markdown(rows)
            table_text = md_tbl or raw_text
            body = f"## 1. 测试用例明细\n\n{table_text}\n"
            return [
                ParsedUnit(
                    sub_key=None,
                    title=base_title[:180],
                    summary=clamp_summary(f"{base_title}: {max(0, len(rows) - 1)} test case row(s)"),
                    content=body,
                    content_hash=sha256_text(raw_text),
                    content_kind="markdown",
                    tags=[context.category, context.scenario, "test", "csv"],
                    entities=list(dict.fromkeys(_CASE_ID_RE.findall(table_text)))[:30],
                )
            ]

        import openpyxl

        wb = openpyxl.load_workbook(str(raw_path), read_only=True, data_only=True)
        try:
            sheets: list[tuple[str, str, str]] = []
            for sname in wb.sheetnames:
                ws = wb[sname]
                rows = [[str(c if c is not None else "") for c in r] for r in ws.iter_rows(values_only=True)]
                md_tbl = rows_to_markdown(rows)
                if not md_tbl:
                    continue
                canonical = "\n".join(",".join(r) for r in rows if any(c.strip() for c in r))
                sheets.append((sname, md_tbl, canonical))
        finally:
            wb.close()

        if not sheets:
            raise ValueError(f"Test workbook '{raw_path.name}' has no non-empty sheets.")

        multi = len(sheets) > 1
        units: list[ParsedUnit] = []
        for idx, (sname, md_tbl, canonical) in enumerate(sheets, start=1):
            title = f"{base_title} - {sname}" if multi else base_title
            units.append(
                ParsedUnit(
                    sub_key=slugify_unit_key(sname, idx, fallback_prefix="sheet", allow_underscore=True) if multi else None,
                    title=title[:180],
                    summary=clamp_summary(f"{title}: test cases from {raw_path.name} ({sname})"),
                    content=f"## 1. {sname} 测试点\n\n{md_tbl}\n",
                    content_hash=sha256_text(f"{sname}\n{canonical}"),
                    content_kind="markdown",
                    tags=[context.category, context.scenario, "test", "excel"],
                    entities=list(dict.fromkeys(_CASE_ID_RE.findall(md_tbl)))[:30],
                    source_section=sname,
                )
            )
        return units
