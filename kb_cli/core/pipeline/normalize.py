"""Deterministic Markdown normalization stage (single H1, non-skipping headings, fenced code tags)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import find_doc_dir, staging_dir
from kb_cli.core.pipeline.sources import load_sync_state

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


_CODE_CONST_RE = re.compile(r"\b([A-Z][A-Z0-9_]{3,})\b")


def _extract_code_highlights(raw_text: str) -> tuple[list[str], list[str]]:
    """Extract notable constants/error codes and leading doc/comment lines without dumping full source."""
    constants: list[str] = []
    seen_const: set[str] = set()
    for m in _CODE_CONST_RE.finditer(raw_text):
        tok = m.group(1)
        if tok not in seen_const:
            seen_const.add(tok)
            constants.append(tok)
            if len(constants) >= 30:
                break

    comments: list[str] = []
    for line in raw_text.splitlines()[:80]:
        s = line.strip()
        if s.startswith(("# ", "// ", "* ", "/* ", '"""', "'''")):
            cleaned = s.lstrip("#/* ").strip().strip('"').strip("'").strip()
            if cleaned and len(cleaned) > 2:
                comments.append(cleaned)
                if len(comments) >= 12:
                    break
    return constants, comments


def _render_code_doc(payload: dict[str, Any]) -> str:
    pr = payload["parse_result"]
    title = pr["title"]
    rel_path = payload["rel_path"]
    source_id = payload["source_id"]
    scenario = payload["scenario"]
    raw_path = payload.get("raw_path") or f"{source_id}/{rel_path}"
    commit_sha = payload.get("commit_sha")

    symbols = pr.get("symbols") or []
    edges = pr.get("edges") or []
    constants, comments = _extract_code_highlights(payload.get("redacted_text") or "")

    lines: list[str] = [
        f"# {title}",
        "",
        "## 1. 核心职责与入口",
        "",
        f"- **所属分类**：`code / {scenario}`",
        f"- **源文件路径**：`{source_id}/{rel_path}`",
        f"- **原始代码路径**：`{raw_path}`",
    ]
    if commit_sha:
        lines.append(f"- **Git Commit**：`{commit_sha}`")
    lines.extend(
        [
            f"- **核心功能**：{pr['summary']}",
            "",
            "## 2. 关键逻辑与核心方法",
            "",
        ]
    )
    if symbols:
        for sym in symbols[:50]:
            sig = sym.get("signature") or sym.get("qualified_name") or sym.get("name")
            lines.append(f"- `{sym['kind']}` `{sig}` (L{sym['start_line']}-L{sym['end_line']})")
        if len(symbols) > 50:
            lines.append(f"- ... 共 {len(symbols)} 个符号")
        lines.append("")
    else:
        lines.extend(["- 未提取到显式符号。", ""])

    lines.extend(["### 2.1 关键标识与注释摘要", ""])
    if comments:
        for c in comments:
            lines.append(f"- {c}")
    if constants:
        lines.append(f"- **关键常量/错误码**：{', '.join(f'`{c}`' for c in constants)}")
    if not comments and not constants:
        lines.append("- 无额外常量或注释摘录。")

    lines.extend(
        [
            "",
            "## 3. 数据表与外部依赖",
            "",
            "| 依赖类型 | 目标 | 位置 |",
            "|---|---|---|",
        ]
    )
    if edges:
        for e in edges[:50]:
            lines.append(
                f"| `{e['edge_type']}` | `{e['target_name']}` | `{e['file_path']}:{e['line_no']}` |"
            )
    else:
        lines.append("| 无 | - | - |")

    lines.extend(
        [
            "",
            "## 4. 异常处理与常见排查点",
            "",
            f"- 需要查看完整源码时，请直接访问 `{raw_path}` 或执行 `kb-cli fetch <doc_id> --file raw`。",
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
    if payload.get("body_format") == "markdown":
        return normalize_markdown_body(payload["redacted_text"], title)
    if payload.get("markdown_body"):
        return normalize_markdown_body(payload["markdown_body"], title)
    if ext == ".md":
        return normalize_markdown_body(payload["redacted_text"], title)
    return _render_structured_plain_doc(payload)


_ENH_START = "<!-- kb-cli:extraction:start -->"
_ENH_END = "<!-- kb-cli:extraction:end -->"


def split_extraction_section(md_text: str) -> tuple[str, str | None]:
    """Split a doc.md into (base_md, extraction_block_with_markers | None)."""
    s_idx = md_text.find(_ENH_START)
    e_idx = md_text.find(_ENH_END)
    if s_idx != -1 and e_idx != -1 and e_idx > s_idx:
        end_pos = e_idx + len(_ENH_END)
        enh_block = md_text[s_idx:end_pos]
        base = (md_text[:s_idx].rstrip() + "\n" + md_text[end_pos:].lstrip()).rstrip() + "\n"
        return base, enh_block
    return md_text, None


def normalize_items(
    root: Path,
    *,
    changed: bool = True,
    doc_id: str | None = None,
    reprocess: bool = False,
    categories: list[str] | None = None,
    doc_ids: set[str] | None = None,
    staging_root: Path | None = None,
) -> dict[str, Any]:
    """Normalize staged documents (or reprocess existing docs) into kb/sources/staging/<doc_id>/normalized.md."""
    normalized_ids: list[str] = []
    proposed_ids: list[str] = []

    if reprocess:
        import os
        from kb_cli.core.pipeline.meta import extract_sections

        docs_root = root / "kb" / "docs"
        if not docs_root.is_dir():
            return {"normalized": 0, "doc_ids": [], "proposed": []}

        if doc_id:
            ddir = find_doc_dir(root, doc_id)
            doc_dirs = [ddir] if ddir else []
        else:
            doc_dirs = sorted(p.parent for p in docs_root.glob("*/*/*/doc.meta.json"))

        for ddir in doc_dirs:
            meta_path = ddir / "doc.meta.json"
            md_path = ddir / "doc.md"
            if not meta_path.is_file() or not md_path.is_file():
                continue
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            did = meta["doc_id"]
            if categories and meta.get("category") not in categories:
                continue

            existing_md = md_path.read_text(encoding="utf-8")
            base_existing, enh_block = split_extraction_section(existing_md)
            sdir = staging_dir(root, did)
            ingested_file = sdir / "ingested.json"
            if ingested_file.is_file():
                payload = json.loads(ingested_file.read_text(encoding="utf-8"))
                norm_base = normalize_doc_payload(payload)
            else:
                norm_base = normalize_markdown_body(base_existing, meta["title"])

            norm_md = f"{norm_base.rstrip()}\n\n{enh_block}\n" if enh_block else norm_base
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "normalized.md").write_text(norm_md, encoding="utf-8")

            is_locked = bool((meta.get("governance") or {}).get("lock_human_edits"))
            if is_locked:
                if norm_md != existing_md:
                    prop_meta = json.loads(json.dumps(meta))
                    prop_meta["sections"] = extract_sections(norm_md)
                    new_rev = int((meta.get("governance") or {}).get("revision", 1)) + 1
                    prop_meta["governance"]["revision"] = new_rev
                    (ddir / "doc.md.proposed").write_text(norm_md, encoding="utf-8")
                    (ddir / "doc.meta.proposed.json").write_text(
                        json.dumps(prop_meta, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    meta["governance"]["revision"] = new_rev
                    tmp_m = ddir / "doc.meta.json.tmp"
                    tmp_m.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                    os.replace(tmp_m, meta_path)
                    proposed_ids.append(did)
            else:
                if norm_md != existing_md:
                    meta["sections"] = extract_sections(norm_md)
                    meta["governance"]["revision"] = int((meta.get("governance") or {}).get("revision", 1)) + 1
                    tmp_m = ddir / "doc.meta.json.tmp"
                    tmp_md = ddir / "doc.md.tmp"
                    tmp_m.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                    tmp_md.write_text(norm_md, encoding="utf-8")
                    os.replace(tmp_m, meta_path)
                    os.replace(tmp_md, md_path)
                normalized_ids.append(did)

        return {"normalized": len(normalized_ids), "doc_ids": normalized_ids, "proposed": proposed_ids}

    staging_root = staging_root or staging_dir(root, "")
    if not staging_root.is_dir():
        return {"normalized": 0, "doc_ids": [], "proposed": []}

    target_ids = doc_ids
    if doc_id:
        target_ids = {doc_id}
    elif changed and doc_ids is None:
        state = load_sync_state(root)
        target_ids = set()
        for src_state in (state.get("sources") or {}).values():
            for item in (src_state.get("items") or {}).values():
                if item.get("status") in ("pending", "committing"):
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

    return {"normalized": len(normalized_ids), "doc_ids": normalized_ids, "proposed": proposed_ids}
