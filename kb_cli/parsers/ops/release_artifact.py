"""Release artifact version manifest parser."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import yaml

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.common import rows_to_markdown
from kb_cli.parsers.models import ParsedUnit, ParserContext


class ReleaseArtifactParser(BaseParser):
    """Parse artifact version manifests (.json, .yaml, .yml, .csv, .txt, .md, .xml)."""

    name = "release_artifact"
    supported_extensions = (".json", ".yaml", ".yml", ".csv", ".txt", ".md", ".xml")

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        ext = raw_path.suffix.lower()
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name

        artifacts: list[tuple[str, str, str]] = []
        if ext in (".json", ".yaml", ".yml"):
            try:
                loaded = json.loads(raw_text) if ext == ".json" else yaml.safe_load(raw_text)
                items: list[Any] = []
                if isinstance(loaded, list):
                    items = loaded
                elif isinstance(loaded, dict):
                    items = loaded.get("artifacts") or loaded.get("packages") or loaded.get("dependencies") or []
                    if not items:
                        for k, v in loaded.items():
                            if isinstance(v, (str, int, float)):
                                artifacts.append((str(k), str(v), "-"))
                for it in items:
                    if isinstance(it, dict):
                        name = str(it.get("name") or it.get("artifact") or it.get("id") or "")
                        ver = str(it.get("version") or it.get("tag") or "")
                        digest = str(it.get("digest") or it.get("sha256") or "-")
                        if name:
                            artifacts.append((name, ver, digest))
            except Exception:
                pass
        elif ext == ".csv":
            rows = list(csv.reader(raw_text.splitlines()))
            tbl = rows_to_markdown(rows)
            md = f"## 1. 制品清单\n\n{tbl}\n"
            return [
                ParsedUnit(
                    sub_key=None,
                    title=title[:180],
                    summary=clamp_summary(f"{title}: {max(0, len(rows) - 1)} artifact entries"),
                    content=md,
                    content_hash=sha256_text(raw_text),
                    content_kind="markdown",
                    tags=[context.category, context.scenario, "artifact"],
                )
            ]

        lines = [
            "## 1. 制品版本概览",
            "",
            f"- **所属分类**：`{context.category} / {context.scenario}`",
            f"- **源文件**：`{context.rel_path or raw_path.name}`",
            f"- **制品条目数**：{len(artifacts)}",
            "",
        ]
        if artifacts:
            lines.extend(["## 2. 制品明细", "", "| 制品名称 | 版本 | 摘要/校验 |", "|---|---|---|"])
            for name, ver, digest in artifacts[:200]:
                lines.append(f"| `{name}` | `{ver}` | `{digest}` |")
            lines.append("")
        else:
            lines.extend(["## 2. 原文内容", "", "```text", raw_text.rstrip(), "```", ""])

        entities = list(dict.fromkeys(name for name, _, _ in artifacts))[:40]
        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=clamp_summary(f"{title}: {len(artifacts)} artifact version record(s)"),
                content="\n".join(lines),
                content_hash=sha256_text(raw_text),
                content_kind="markdown",
                tags=[context.category, context.scenario, "artifact"],
                entities=entities,
            )
        ]
