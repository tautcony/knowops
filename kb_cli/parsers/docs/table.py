"""Tabular document parser for Excel (.xlsx/.xlsm) and CSV (.csv) with multi-sheet splitting."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.common import rows_to_markdown, slugify_unit_key
from kb_cli.parsers.models import ParsedUnit, ParserContext

_ENTITY_RE = re.compile(r"\b(?:[A-Z]{2,6}[-_][A-Z0-9_-]{2,}|[A-Za-z][A-Za-z0-9_]*\.[A-Za-z0-9_]+)\b")


class DocTableParser(BaseParser):
    """Parse .xlsx/.xlsm/.csv data dictionaries and user stories, splitting multi-sheet workbooks."""

    name = "doc_table"
    supported_extensions = (".xlsx", ".xlsm", ".csv")
    extension_languages = {".csv": "csv"}

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        ext = raw_path.suffix.lower()
        base_title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name

        if ext == ".csv":
            raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
            rows = list(csv.reader(raw_text.splitlines()))
            md_tbl = rows_to_markdown(rows)
            table_text = md_tbl or raw_text
            body = f"## 1. 表格明细\n\n{table_text}\n"
            return [
                ParsedUnit(
                    sub_key=None,
                    title=base_title[:180],
                    summary=clamp_summary(f"{base_title}: {len(rows)} row(s) CSV table"),
                    content=body,
                    content_hash=sha256_text(raw_text),
                    content_kind="markdown",
                    tags=[context.category, context.scenario, "csv"],
                    entities=list(dict.fromkeys(_ENTITY_RE.findall(table_text)))[:30],
                )
            ]

        import openpyxl

        wb = openpyxl.load_workbook(str(raw_path), read_only=True, data_only=True)
        try:
            sheet_units: list[tuple[str, str, str]] = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows = [[str(cell if cell is not None else "") for cell in row] for row in ws.iter_rows(values_only=True)]
                md_tbl = rows_to_markdown(rows)
                if not md_tbl:
                    continue
                canonical = "\n".join(",".join(r) for r in rows if any(c.strip() for c in r))
                sheet_units.append((sheet_name, md_tbl, canonical))
        finally:
            wb.close()

        if not sheet_units:
            raise ValueError(f"Workbook '{raw_path.name}' has no non-empty sheets.")

        multi = len(sheet_units) > 1
        units: list[ParsedUnit] = []
        for idx, (sheet_name, md_tbl, canonical) in enumerate(sheet_units, start=1):
            section_heading = "数据字典明细" if context.scenario == "data_dictionary" else "明细表"
            body = f"## 1. {sheet_name} ({section_heading})\n\n{md_tbl}\n"
            sub_key = slugify_unit_key(sheet_name, idx, fallback_prefix="sheet", allow_underscore=True) if multi else None
            title = f"{base_title} - {sheet_name}" if multi else base_title
            units.append(
                ParsedUnit(
                    sub_key=sub_key,
                    title=title[:180],
                    summary=clamp_summary(f"{title}: structured table extracted from {raw_path.name} ({sheet_name})"),
                    content=body,
                    content_hash=sha256_text(f"{sheet_name}\n{canonical}"),
                    content_kind="markdown",
                    tags=[context.category, context.scenario, "excel"],
                    entities=list(dict.fromkeys(_ENTITY_RE.findall(md_tbl)))[:30],
                    source_section=sheet_name,
                    extra={"sheet_name": sheet_name},
                )
            )
        return units
