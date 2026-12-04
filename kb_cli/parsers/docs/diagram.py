"""Diagram parser: localizes diagram assets to ./assets/ and extracts searchable text."""

from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

from kb_cli.core.doc_utils import sha256_bytes, sha256_text
from kb_cli.core.redact import redact_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.models import ParsedUnit, ParserContext


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    return None


def _extract_xml_labels(text: str) -> list[str]:
    labels: list[str] = []
    try:
        root = ET.fromstring(text)
        for elem in root.iter():
            for attr in ("value", "label", "title", "name"):
                val = elem.attrib.get(attr)
                if val and val.strip():
                    cleaned = re.sub(r"<[^>]+>", " ", val).strip()
                    if cleaned:
                        labels.append(cleaned)
            if elem.text and elem.text.strip():
                cleaned = elem.text.strip()
                if cleaned and len(cleaned) < 200:
                    labels.append(cleaned)
    except Exception:
        pass
    return list(dict.fromkeys(labels))


class DocDiagramParser(BaseParser):
    """Localize diagram files into assets/ and generate structured searchable Markdown."""

    name = "doc_diagram"
    supported_extensions = (".png", ".jpg", ".jpeg", ".svg", ".drawio", ".puml", ".mmd", ".mermaid", ".md")

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        ext = raw_path.suffix.lower()
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name
        rel_path = context.rel_path or raw_path.name

        if ext == ".md":
            raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
            redacted, redactions = redact_text(raw_text)
            for line in redacted.splitlines():
                m = re.match(r"^#\s+(.+)$", line.strip())
                if m:
                    title = m.group(1).strip()
                    break
            return [
                ParsedUnit(
                    sub_key=None,
                    title=title[:180],
                    summary=clamp_summary(redacted[:240], fallback=f"Diagram documentation {rel_path}"),
                    markdown_body=redacted,
                    content_hash=sha256_text(raw_text),
                    tags=[context.category, context.scenario, "diagram"],
                    extra={"redacted_count": redactions},
                )
            ]

        raw_bytes = raw_path.read_bytes()
        safe_asset_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_path.name)
        assets: list[tuple[str, bytes]] = [(safe_asset_name, raw_bytes)]

        lines: list[str] = [
            "## 1. 图表资源与定位",
            "",
            f"- **所属分类**：`{context.category} / {context.scenario}`",
            f"- **源文件**：`{rel_path}`",
            f"- **本地化资源**：`./assets/{safe_asset_name}`",
            "",
            f"![{title}](./assets/{safe_asset_name})",
            "",
            "## 2. 结构化文字说明",
            "",
        ]

        entities: list[str] = []
        redactions = 0

        if ext in (".svg", ".drawio"):
            text_content = raw_bytes.decode("utf-8", errors="replace")
            redacted_src, redactions = redact_text(text_content)
            labels = _extract_xml_labels(redacted_src)
            if labels:
                lines.append("### 识别节点与标签")
                lines.append("")
                for lbl in labels[:80]:
                    lines.append(f"- {lbl}")
                entities = [lbl for lbl in labels[:30] if len(lbl) <= 64]
            else:
                lines.append(f"- XML/矢量图文件 `{safe_asset_name}`（{len(raw_bytes)} 字节）。")
        elif ext in (".puml", ".mmd", ".mermaid"):
            text_content = raw_bytes.decode("utf-8", errors="replace")
            redacted_src, redactions = redact_text(text_content)
            fence_lang = "mermaid" if ext in (".mmd", ".mermaid") else "text"
            lines.extend([f"```{fence_lang}", redacted_src.rstrip(), "```"])
        else:
            dims = _png_dimensions(raw_bytes) if ext == ".png" else None
            dim_str = f"{dims[0]}x{dims[1]}" if dims else "unknown"
            lines.append(f"- 光栅图文件 `{safe_asset_name}`（格式 `{ext.lstrip('.')}`，尺寸 `{dim_str}`，大小 {len(raw_bytes)} 字节）。")

        lines.append("")
        md_body = "\n".join(lines)
        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=clamp_summary(f"{title}: localized diagram asset ./assets/{safe_asset_name}"),
                markdown_body=md_body,
                content_hash=sha256_bytes(raw_bytes),
                tags=[context.category, context.scenario, "diagram"],
                entities=entities,
                assets=assets,
                extra={"redacted_count": redactions},
            )
        ]
