"""Deterministic Markdown normalization stage (single H1, non-skipping headings, fenced code tags)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from kb_cli.core.doc_utils import find_doc_dir, staging_dir, utc_now_iso
from kb_cli.core.io_utils import atomic_write_json, atomic_write_text
from kb_cli.core.pipeline.sources import load_sync_state
from kb_cli.parsers import ensure_builtin_parsers_registered, resolve_extension_language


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
    ensure_builtin_parsers_registered()
    lang = resolve_extension_language(ext, payload.get("parser_name"))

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

    if category == "code" or payload.get("content_kind") == "code_source":
        return _render_code_doc(payload)
    if payload.get("content_kind") == "markdown":
        return normalize_markdown_body(payload["redacted_text"], title)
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
        from kb_cli.core.pipeline.meta import apply_meta_items

        docs_root = root / "kb" / "docs"
        if not docs_root.is_dir():
            return {"normalized": 0, "doc_ids": [], "proposed": []}

        if doc_id:
            ddir = find_doc_dir(root, doc_id)
            doc_dirs = [ddir] if ddir else []
        else:
            doc_dirs = sorted(p.parent for p in docs_root.glob("*/*/*/doc.meta.json"))

        reprocess_root = staging_root or staging_dir(root, "")
        reprocess_ids: list[str] = []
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
            sdir = reprocess_root / did
            sdir.mkdir(parents=True, exist_ok=True)
            ingested_file = sdir / "ingested.json"
            if ingested_file.is_file():
                payload = json.loads(ingested_file.read_text(encoding="utf-8"))
                norm_base = normalize_doc_payload(payload)
            else:
                norm_base = normalize_markdown_body(base_existing, meta["title"])
                src = meta.get("source") or {}
                git_obj = src.get("git") if isinstance(src.get("git"), dict) else {}
                synth_payload = {
                    "doc_id": did,
                    "source_id": src.get("source_id") or "manual",
                    "source_type": src.get("source_type") or "local_dir",
                    "source_key": src.get("source_key") or f"manual:{did}",
                    "source_section": src.get("source_section"),
                    "raw_path": src.get("raw_path") or "",
                    "rel_path": git_obj.get("file_path") or Path(src.get("raw_path") or f"{did}.md").name,
                    "category": meta.get("category") or "other",
                    "scenario": meta.get("scenario") or "config_files",
                    "owner": (meta.get("governance") or {}).get("owner"),
                    "standard_source": src.get("standard_source"),
                    "commit_sha": git_obj.get("commit_sha"),
                    "commit_time": git_obj.get("commit_time"),
                    "repo_url": git_obj.get("repo_url"),
                    "branch": git_obj.get("branch"),
                    "content_hash": src.get("content_hash") or "",
                    "pipeline_version": src.get("pipeline_version") or "",
                    "parser_name": "text",
                    "redacted_count": 0,
                    "redacted_text": base_existing,
                    "content_kind": "markdown",
                    "has_assets": (ddir / "assets").is_dir(),
                    "parse_result": {
                        "title": meta.get("title") or did,
                        "summary": meta.get("summary") or "",
                        "tags": list(meta.get("tags") or []),
                        "entities": list(meta.get("entities") or []),
                        "symbols": [],
                        "edges": [],
                    },
                    "ingested_at": src.get("ingested_at") or utc_now_iso(),
                }
                atomic_write_json(ingested_file, synth_payload)

            norm_md = f"{norm_base.rstrip()}\n\n{enh_block}\n" if enh_block else norm_base
            atomic_write_text(sdir / "normalized.md", norm_md)
            reprocess_ids.append(did)

        if not reprocess_ids:
            return {"normalized": 0, "doc_ids": [], "proposed": []}

        meta_rep = apply_meta_items(
            root,
            doc_ids=set(reprocess_ids),
            staging_root=reprocess_root,
            validate=True,
        )
        return {
            "normalized": len(meta_rep["updated"]),
            "doc_ids": meta_rep["updated"],
            "proposed": meta_rep["proposed"],
        }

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
            for frec in (src_state.get("files") or {}).values():
                units = frec.get("units") or {}
                if units:
                    for urec in units.values():
                        if urec.get("status") in ("pending", "committing") and urec.get("doc_id"):
                            target_ids.add(urec["doc_id"])
                elif frec.get("status") in ("pending", "committing") and frec.get("doc_id"):
                    target_ids.add(frec["doc_id"])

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
