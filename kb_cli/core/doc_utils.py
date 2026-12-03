"""Shared document path, doc_id, glob matching, and hashing utilities."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

ALLOWED_PLAIN_EXTENSIONS = {
    ".md",
    ".txt",
    ".java",
    ".sql",
    ".pkg",
    ".prc",
    ".sh",
    ".yaml",
    ".yml",
    ".json",
    ".properties",
    ".xml",
    ".csv",
    ".log",
}

DEFAULT_NORMALIZE_PATTERNS = [
    r"_v\d+(\.\d+)*$",
    r"-v\d+(\.\d+)*$",
    r"_20\d{6}$",
    r"-20\d{6}$",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def expand_braces(pattern: str) -> list[str]:
    """Expand a single {...} brace group into multiple glob patterns."""
    match = re.search(r"\{([^{}]+)\}", pattern)
    if not match:
        return [pattern]
    prefix = pattern[: match.start()]
    suffix = pattern[match.end() :]
    results: list[str] = []
    for alt in match.group(1).split(","):
        results.extend(expand_braces(f"{prefix}{alt.strip()}{suffix}"))
    return results


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    # Convert POSIX glob with ** support to regex
    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 3] == "**/":
            parts.append("(?:.+/)?")
            i += 3
        elif pattern[i : i + 2] == "**":
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(parts) + "$")


def match_glob(rel_path: str, pattern: str) -> bool:
    rel_posix = PurePosixPath(rel_path).as_posix().lstrip("./")
    for expanded in expand_braces(pattern):
        if _glob_to_regex(expanded).match(rel_posix):
            return True
    return False


def match_path_mapping(rel_path: str, path_mappings: list[dict[str, Any]]) -> dict[str, Any] | None:
    for mapping in path_mappings:
        glob_pat = mapping.get("glob")
        if glob_pat and match_glob(rel_path, glob_pat):
            return mapping
    return None


def normalize_source_key(
    source_id: str,
    rel_path: str,
    source_type: str,
    patterns: list[str] | None = None,
) -> str:
    rel_posix = PurePosixPath(rel_path).as_posix().lstrip("./")
    if source_type == "git":
        return f"{source_id}:{rel_posix}"
    p = PurePosixPath(rel_posix)
    stem = p.stem
    for pat in patterns or DEFAULT_NORMALIZE_PATTERNS:
        stem = re.sub(pat, "", stem)
    norm_name = f"{stem}{p.suffix}"
    norm_rel = str(p.parent / norm_name) if str(p.parent) != "." else norm_name
    return f"{source_id}:{norm_rel}"


def make_doc_id(source_key: str) -> str:
    """Derive a deterministic, schema-valid doc_id (^[a-z0-9][a-z0-9-]{2,96}$)."""
    digest = hashlib.sha256(source_key.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", source_key.lower()).strip("-")
    if not slug:
        slug = "doc"
    max_slug = 96 - len(digest) - 1
    slug = slug[:max_slug].strip("-") or "doc"
    doc_id = f"{slug}-{digest}"
    if len(doc_id) < 3:
        doc_id = f"doc-{digest}"
    return doc_id


def doc_dir(root: Path, category: str, scenario: str, doc_id: str) -> Path:
    return root / "kb" / "docs" / category / scenario / doc_id


def find_doc_dir(root: Path, doc_id: str) -> Path | None:
    docs_root = root / "kb" / "docs"
    if not docs_root.is_dir():
        return None
    for meta_path in docs_root.glob(f"*/*/{doc_id}/doc.meta.json"):
        return meta_path.parent
    for md_path in docs_root.glob(f"*/*/{doc_id}/doc.md"):
        return md_path.parent
    return None


def staging_dir(root: Path, doc_id: str) -> Path:
    return root / "sources" / "staging" / doc_id
