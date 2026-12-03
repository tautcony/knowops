"""Deterministic Markdown normalization stage (single H1, non-skipping headings, fenced code tags)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import find_doc_dir, staging_dir
from kb_cli.core.sources import load_sync_state

_EXT_LANG_MAP = {
    ".java": "java",
    ".sql": "sql",
    ".sh": "bash",
    ".pkg": "plsql",
    ".prc": "plsql",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".xml": "xml",
    ".properties": "properties",
    ".csv": "csv",
    ".log": "text",
    ".txt": "text",
}


def normalize_markdown_body(raw_md: str, title: str) -> str:
    """Normalize Markdown so there is a single H1 matching title, no skipped heading levels, and tagged fences."""
    lines = raw_md.splitlines()
    out: list[str] = [f"# {title}", ""]
    in_fence = False
    prev_level = 1
    saw_first_h1 = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
                lang = stripped[3:].strip()
                out.append(f"```{lang}" if lang else "```text")
            else:
                in_fence = False
                out.append("```")
            continue

        if in_fence:
            out.append(line)
            continue

        hm = re.match(r"^(#{1,6})\s+(.+)$", line)
        if hm:
            level = len(hm.group(1))
            heading_text = hm.group(2).strip()
            if level == 1 and not saw_first_h1 and heading_text == title:
                saw_first_h1 = True
                continue
            if level == 1:
                level = 2
            if level > prev_level + 1:
                level = prev_level + 1
            prev_level = level
            out.append(f"{'#' * level} {heading_text}")
            continue

        out.append(line)

    if in_fence:
        out.append("```")

    return "\n".join(out).rstrip() + "\n"


def _render_code_doc(payload: dict[str, Any]) -> str:
    pr = payload["parse_result"]
    title = pr["title"]
    rel_path = payload["rel_path"]
    source_id = payload["source_id"]
    scenario = payload["scenario"]
    ext = Path(rel_path).suffix.lower()
    lang = _EXT_LANG_MAP.get(ext, "text")

    symbols = pr.get("symbols") or []
    edges = pr.get("edges") or []

    lines: list[str] = [
        f"# {title}",
        "",
        "## 1. 核心职责与入口",
        "",
        f"- **所属分类**：`code / {scenario}`",
        f"- **源文件路径**：`{source_id}/{rel_path}`",
        f"- **核心功能**：{pr['summary']}",
        "",
        "## 2. 关键逻辑与核心方法",
        "",
    ]
    if symbols:
        for sym in symbols[:20]:
            sig = sym.get("signature") or sym.get("qualified_name") or sym.get("name")
            lines.append(f"- `{sym['kind']}` `{sig}` (L{sym['start_line']}-L{sym['end_line']})")
        lines.append("")

    lines.extend(
        [
            "### 2.1 源码内容",
            "",
            f"```{lang}",
            payload["redacted_text"].rstrip(),
            "```",
            "",
            "## 3. 数据表与外部依赖",
            "",
            "| 依赖类型 | 目标 | 解析状态 | 位置 |",
            "|---|---|---|---|",
        ]
    )
    if edges:
        for e in edges[:50]:
            lines.append(
                f"| `{e['edge_type']}` | `{e['target_name']}` | `{e['resolution_status']}` | `{e['file_path']}:{e['line_no']}` |"
            )
    else:
        lines.append("| 无 | - | - | - |")

    lines.extend(
        [
            "",
            "## 4. 异常处理与常见排查点",
            "",
            "- 详见源码内异常定义与关联错误码。",
            "",
        ]
    )
    return "\n".join(lines)


def _render_structured_plain_doc(payload: dict[str, Any]) -> str:
    pr = payload["parse_result"]
    title = pr["title"]
    rel_path = payload["rel_path"]
    category = payload["category"]
    scenario = payload["scenario"]
    ext = Path(rel_path).suffix.lower()
    lang = _EXT_LANG_MAP.get(ext, "text")

    lines = [
        f"# {title}",
        "",
        "## 1. 概述与适用范围",
        "",
        f"- **所属分类**：`{category} / {scenario}`",
        f"- **源文件**：`{rel_path}`",
        f"- **摘要**：{pr['summary']}",
        "",
        "## 2. 明细内容",
        "",
        f"```{lang}",
        payload["redacted_text"].rstrip(),
        "```",
        "",
    ]
    return "\n".join(lines)


def normalize_doc_payload(payload: dict[str, Any]) -> str:
    """Produce deterministic normalized doc.md content from an ingested payload."""
    category = payload["category"]
    rel_path = payload["rel_path"]
    ext = Path(rel_path).suffix.lower()
    title = payload["parse_result"]["title"]

    if category == "code":
        return _render_code_doc(payload)
    if ext == ".md":
        return normalize_markdown_body(payload["redacted_text"], title)
    return _render_structured_plain_doc(payload)


def normalize_items(
    root: Path,
    *,
    changed: bool = True,
    doc_id: str | None = None,
    reprocess: bool = False,
    categories: list[str] | None = None,
) -> dict[str, Any]:
    """Normalize staged documents (or reprocess existing docs) into sources/staging/<doc_id>/normalized.md."""
    normalized_ids: list[str] = []

    if reprocess and doc_id:
        ddir = find_doc_dir(root, doc_id)
        if ddir and (ddir / "doc.md").is_file() and (ddir / "doc.meta.json").is_file():
            meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
            if categories and meta.get("category") not in categories:
                return {"normalized": 0, "doc_ids": []}
            md_text = (ddir / "doc.md").read_text(encoding="utf-8")
            norm_md = normalize_markdown_body(md_text, meta["title"])
            sdir = staging_dir(root, doc_id)
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "normalized.md").write_text(norm_md, encoding="utf-8")
            return {"normalized": 1, "doc_ids": [doc_id]}

    staging_root = root / "sources" / "staging"
    if not staging_root.is_dir():
        return {"normalized": 0, "doc_ids": []}

    target_ids: set[str] | None = None
    if doc_id:
        target_ids = {doc_id}
    elif changed:
        state = load_sync_state(root)
        target_ids = set()
        for src_state in (state.get("sources") or {}).values():
            for item in (src_state.get("items") or {}).values():
                if item.get("status") in ("pending", "committing", "failed"):
                    target_ids.add(item["doc_id"])

    for sdir in sorted(staging_root.iterdir()):
        if not sdir.is_dir():
            continue
        ingested_file = sdir / "ingested.json"
        if not ingested_file.is_file():
            continue
        did = sdir.name
        if target_ids is not None and did not in target_ids:
            continue
        payload = json.loads(ingested_file.read_text(encoding="utf-8"))
        if categories and payload.get("category") not in categories:
            continue
        norm_md = normalize_doc_payload(payload)
        (sdir / "normalized.md").write_text(norm_md, encoding="utf-8")
        normalized_ids.append(did)

    return {"normalized": len(normalized_ids), "doc_ids": normalized_ids}
