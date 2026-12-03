"""Office document parser for Word (.docx) and PDF (.pdf) with multi-section splitting."""

from __future__ import annotations

import re
from pathlib import Path

from kb_cli.core.doc_utils import sha256_text
from kb_cli.core.redact import redact_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.models import ParsedUnit, ParserContext

_ERROR_CODE_RE = re.compile(r"\b[A-Z]{2,6}[-_][A-Z0-9_-]{2,}\b")
_SPLIT_CHAR_THRESHOLD = 2500


def _slugify_sub_key(text: str, index: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not slug:
        slug = f"sec-{index}"
    return slug[:40]


def _extract_entities(text: str) -> list[str]:
    found = list(dict.fromkeys(_ERROR_CODE_RE.findall(text)))
    return found[:30]


def _table_to_markdown(rows: list[list[str]]) -> list[str]:
    if not rows:
        return []
    width = max(len(r) for r in rows)
    norm_rows = [r + [""] * (width - len(r)) for r in rows]
    header = "| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in norm_rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * width) + " |"
    body = [
        "| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in row) + " |"
        for row in norm_rows[1:]
    ]
    return [header, sep, *body]


class DocOfficeParser(BaseParser):
    """Parse .docx and .pdf documents into structured Markdown (splitting large multi-section docs)."""

    name = "doc_office"
    supported_extensions = (".docx", ".pdf", ".md", ".txt")

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        ext = raw_path.suffix.lower()
        if ext == ".docx":
            return self._parse_docx(raw_path, context)
        if ext == ".pdf":
            return self._parse_pdf(raw_path, context)
        # Fallback for plain text/markdown routed to doc_office
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        redacted, redactions = redact_text(raw_text)
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name
        for line in redacted.splitlines():
            m = re.match(r"^#\s+(.+)$", line.strip())
            if m:
                title = m.group(1).strip()
                break
        return [
            ParsedUnit(
                sub_key=None,
                title=title,
                summary=clamp_summary(redacted[:240], fallback=f"{title} ({context.category}/{context.scenario})"),
                markdown_body=redacted,
                content_hash=sha256_text(raw_text),
                tags=[context.category, context.scenario, "office"],
                entities=_extract_entities(redacted),
                extra={"redacted_count": redactions},
            )
        ]

    def _parse_docx(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        import docx  # type: ignore[import-untyped]

        document = docx.Document(str(raw_path))
        doc_title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name

        # Collect ordered blocks (headings, paragraphs, tables) in document body order
        sections: list[tuple[str, list[str]]] = []
        current_heading: str | None = None
        current_lines: list[str] = []

        # Iterate body children to preserve paragraph/table interleaving
        para_map = {p._element: p for p in document.paragraphs}
        table_map = {t._element: t for t in document.tables}

        for child in document.element.body:
            if child in para_map:
                para = para_map[child]
                text = para.text.strip()
                if not text:
                    continue
                style_name = (para.style.name if para.style else "") or ""
                if style_name.lower().startswith("heading"):
                    m = re.search(r"(\d+)", style_name)
                    level = int(m.group(1)) if m else 2
                    if level == 1:
                        if current_heading is not None or current_lines:
                            sections.append((current_heading or doc_title, current_lines))
                        current_heading = text
                        current_lines = []
                    else:
                        md_level = min(6, max(2, level))
                        current_lines.append(f"{'#' * md_level} {text}")
                        current_lines.append("")
                elif style_name.lower() == "title":
                    doc_title = text
                else:
                    current_lines.append(text)
                    current_lines.append("")
            elif child in table_map:
                tbl = table_map[child]
                rows = [[cell.text.strip() for cell in row.cells] for row in tbl.rows]
                md_tbl = _table_to_markdown(rows)
                if md_tbl:
                    current_lines.extend(md_tbl)
                    current_lines.append("")

        if current_heading is not None or current_lines:
            sections.append((current_heading or doc_title, current_lines))

        if not sections:
            raise ValueError(f"DOCX file '{raw_path.name}' contains no extractable text.")

        full_text = "\n".join("\n".join(lines) for _, lines in sections)
        if len(sections) > 1 and len(full_text) >= _SPLIT_CHAR_THRESHOLD:
            units: list[ParsedUnit] = []
            for idx, (sec_title, sec_lines) in enumerate(sections, start=1):
                raw_sec = "\n".join(sec_lines).strip()
                redacted, redactions = redact_text(raw_sec)
                sub_key = _slugify_sub_key(sec_title, idx)
                body = f"## {sec_title}\n\n{redacted}\n"
                units.append(
                    ParsedUnit(
                        sub_key=sub_key,
                        title=f"{doc_title} - {sec_title}"[:180],
                        summary=clamp_summary(redacted[:240], fallback=f"{doc_title}: {sec_title}"),
                        markdown_body=body,
                        content_hash=sha256_text(f"{sec_title}\n{raw_sec}"),
                        tags=[context.category, context.scenario, "docx"],
                        entities=_extract_entities(redacted),
                        source_section=sec_title,
                        extra={"redacted_count": redactions},
                    )
                )
            return units

        # Single-unit output
        merged_lines: list[str] = []
        for sec_title, sec_lines in sections:
            if sec_title != doc_title or len(sections) > 1:
                merged_lines.append(f"## {sec_title}")
                merged_lines.append("")
            merged_lines.extend(sec_lines)
        raw_merged = "\n".join(merged_lines).strip()
        redacted, redactions = redact_text(raw_merged)
        return [
            ParsedUnit(
                sub_key=None,
                title=doc_title[:180],
                summary=clamp_summary(redacted[:240], fallback=f"Word document {raw_path.name}"),
                markdown_body=redacted,
                content_hash=sha256_text(raw_merged),
                tags=[context.category, context.scenario, "docx"],
                entities=_extract_entities(redacted),
                extra={"redacted_count": redactions},
            )
        ]

    def _parse_pdf(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        from pypdf import PdfReader

        reader = PdfReader(str(raw_path))
        pages_text: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                pages_text.append(f"## Page {idx}\n\n{txt}")

        if not pages_text:
            raise ValueError(f"PDF '{raw_path.name}' contains no extractable text (possibly scanned image).")

        doc_title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name
        raw_merged = "\n\n".join(pages_text)
        redacted, redactions = redact_text(raw_merged)
        return [
            ParsedUnit(
                sub_key=None,
                title=doc_title[:180],
                summary=clamp_summary(redacted[:240], fallback=f"PDF document {raw_path.name} ({len(reader.pages)} pages)"),
                markdown_body=redacted,
                content_hash=sha256_text(raw_merged),
                tags=[context.category, context.scenario, "pdf"],
                entities=_extract_entities(redacted),
                extra={"redacted_count": redactions, "page_count": len(reader.pages)},
            )
        ]
