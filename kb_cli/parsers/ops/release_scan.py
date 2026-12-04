"""Pipeline security/quality scan issue parser."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import sha256_text
from kb_cli.core.redact import redact_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.docs.table import _rows_to_markdown
from kb_cli.parsers.models import ParsedUnit, ParserContext


class ReleaseScanParser(BaseParser):
    """Parse pipeline scan issues (.json, .sarif, .csv, .txt, .md, .xml)."""

    name = "release_scan"
    supported_extensions = (".json", ".sarif", ".csv", ".txt", ".md", ".xml")

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        redacted, redactions = redact_text(raw_text)
        ext = raw_path.suffix.lower()
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name

        findings: list[tuple[str, str, str, str]] = []
        if ext in (".json", ".sarif"):
            try:
                loaded = json.loads(redacted)
                if isinstance(loaded, dict) and "runs" in loaded:
                    for run in loaded.get("runs") or []:
                        for res in run.get("results") or []:
                            rule_id = str(res.get("ruleId") or "unknown")
                            lvl = str(res.get("level") or "warning")
                            msg = str((res.get("message") or {}).get("text") or "").replace("\n", " ")
                            locs = res.get("locations") or []
                            loc_str = "-"
                            if locs and isinstance(locs[0], dict):
                                phys = locs[0].get("physicalLocation") or {}
                                uri = (phys.get("artifactLocation") or {}).get("uri") or ""
                                line = (phys.get("region") or {}).get("startLine") or ""
                                loc_str = f"{uri}:{line}" if line else uri or "-"
                            findings.append((rule_id, lvl, loc_str, msg))
                elif isinstance(loaded, dict):
                    raw_issues: list[Any] = loaded.get("issues") or loaded.get("findings") or loaded.get("vulnerabilities") or []
                    for it in raw_issues:
                        if isinstance(it, dict):
                            findings.append(
                                (
                                    str(it.get("rule") or it.get("id") or "issue"),
                                    str(it.get("severity") or it.get("level") or "medium"),
                                    str(it.get("file") or it.get("location") or "-"),
                                    str(it.get("message") or it.get("description") or "").replace("\n", " "),
                                )
                            )
            except Exception:
                pass
        elif ext == ".csv":
            rows = list(csv.reader(redacted.splitlines()))
            tbl = _rows_to_markdown(rows)
            return [
                ParsedUnit(
                    sub_key=None,
                    title=title[:180],
                    summary=clamp_summary(f"{title}: {max(0, len(rows) - 1)} scan finding(s)"),
                    markdown_body=f"## 1. 流水线扫描问题\n\n{tbl}\n",
                    content_hash=sha256_text(raw_text),
                    tags=[context.category, context.scenario, "scan"],
                    extra={"redacted_count": redactions},
                )
            ]

        lines = [
            "## 1. 流水线扫描概览",
            "",
            f"- **所属分类**：`{context.category} / {context.scenario}`",
            f"- **源文件**：`{context.rel_path or raw_path.name}`",
            f"- **扫描问题数**：{len(findings)}",
            "",
        ]
        if findings:
            lines.extend(["## 2. 问题明细", "", "| 规则/编号 | 严重级别 | 位置 | 说明 |", "|---|---|---|---|"])
            for rule_id, sev, loc, msg in findings[:200]:
                safe_msg = msg.replace("|", "\\|")
                lines.append(f"| `{rule_id}` | `{sev}` | `{loc}` | {safe_msg} |")
            lines.append("")
        else:
            lines.extend(["## 2. 扫描原文", "", "```text", redacted.rstrip(), "```", ""])

        entities = list(dict.fromkeys(r for r, _, _, _ in findings if r))[:40]
        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=clamp_summary(f"{title}: {len(findings)} scan issue(s) extracted"),
                markdown_body="\n".join(lines),
                content_hash=sha256_text(raw_text),
                tags=[context.category, context.scenario, "scan"],
                entities=entities,
                extra={"redacted_count": redactions},
            )
        ]
