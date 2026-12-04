"""Shared document path, doc_id, glob matching, and hashing utilities."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

JS_TS_EXTENSIONS: tuple[str, ...] = (
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".vue",
)

GENERIC_CODE_EXT_LANG: dict[str, str] = {
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".scala": "scala",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".swift": "swift",
    ".lua": "lua",
    ".r": "r",
    ".groovy": "groovy",
}

GENERIC_CODE_EXTENSIONS: tuple[str, ...] = tuple(sorted(GENERIC_CODE_EXT_LANG.keys()))

CODE_SPECIFIC_EXTENSIONS = {
    ".java",
    ".py",
    ".sql",
    ".pkg",
    ".prc",
    ".sh",
    ".bash",
    *JS_TS_EXTENSIONS,
}

ALL_CODE_EXTENSIONS = CODE_SPECIFIC_EXTENSIONS | set(GENERIC_CODE_EXTENSIONS)

ALLOWED_PLAIN_EXTENSIONS = {
    ".md",
    ".txt",
    ".java",
    ".py",
    ".sql",
    ".pkg",
    ".prc",
    ".sh",
    ".bash",
    ".yaml",
    ".yml",
    ".json",
    ".properties",
    ".xml",
    ".csv",
    ".log",
    *JS_TS_EXTENSIONS,
    *GENERIC_CODE_EXTENSIONS,
}

ALLOWED_RICH_EXTENSIONS = ALLOWED_PLAIN_EXTENSIONS | {
    ".docx",
    ".pdf",
    ".xlsx",
    ".xlsm",
    ".png",
    ".jpg",
    ".jpeg",
    ".svg",
    ".drawio",
    ".puml",
    ".mmd",
    ".mermaid",
    ".out",
    ".err",
    ".conf",
    ".ini",
    ".env",
    ".toml",
}


def is_supported_extension(
    ext: str,
    taxonomy: dict[str, Any] | None = None,
    category: str | None = None,
    scenario: str | None = None,
) -> bool:
    """Check whether file extension is supported by built-in parsers or taxonomy parsers[].formats."""
    norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}" if ext else ""
    if not norm:
        return False
    if norm in ALLOWED_RICH_EXTENSIONS:
        return True
    if taxonomy and category and scenario:
        scn_cfg = (
            (taxonomy.get("categories") or {})
            .get(category, {})
            .get("scenarios", {})
            .get(scenario, {})
        )
        for entry in scn_cfg.get("parsers") or []:
            if not isinstance(entry, dict):
                continue
            formats = [
                str(f).lower() if str(f).startswith(".") else f".{str(f).lower()}"
                for f in (entry.get("formats") or [])
            ]
            if norm in formats:
                return True
    return False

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


def resolve_code_scenario_by_ext(
    rel_path: str,
    taxonomy: dict[str, Any] | None = None,
) -> str | None:
    """Resolve a code scenario under categories.code from file extension."""
    ext = Path(rel_path).suffix.lower()
    if not ext:
        return None
    code_scenarios = ((taxonomy or {}).get("categories") or {}).get("code", {}).get("scenarios") or {}

    # 1. Check explicit scenario parsers[].formats in taxonomy (excluding general/auto)
    for scn_key, scn_cfg in code_scenarios.items():
        if scn_key in ("general", "auto", "*"):
            continue
        for entry in (scn_cfg or {}).get("parsers") or []:
            if not isinstance(entry, dict):
                continue
            formats = [
                str(f).lower() if str(f).startswith(".") else f".{str(f).lower()}"
                for f in (entry.get("formats") or [])
            ]
            if ext in formats:
                return scn_key

    # 2. Built-in specific extension -> scenario fallback
    builtin_map = {
        ".java": "java",
        ".py": "python",
        ".sql": "sql",
        ".sh": "shell",
        ".bash": "shell",
        ".pkg": "db_pkg_prc",
        ".prc": "db_pkg_prc",
        **{ext_item: "js_ts" for ext_item in JS_TS_EXTENSIONS},
    }
    if ext in builtin_map:
        scn = builtin_map[ext]
        if not code_scenarios or scn in code_scenarios:
            return scn

    # 3. Fallback general code scenario for other recognized code extensions
    if ext in ALL_CODE_EXTENSIONS:
        if not code_scenarios or "general" in code_scenarios:
            return "general"
        if "other" in code_scenarios:
            return "other"
    return None


def match_path_mapping(
    rel_path: str,
    path_mappings: list[dict[str, Any]],
    taxonomy: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    for mapping in path_mappings:
        glob_pat = mapping.get("glob")
        if not glob_pat or not match_glob(rel_path, glob_pat):
            continue
        doc_type = str(mapping.get("doc_type") or "").strip()
        cat = mapping.get("category")
        scn = mapping.get("scenario")
        if (not cat or not scn) and "/" in doc_type:
            parts = doc_type.split("/", 1)
            cat = cat or parts[0].strip()
            scn = scn or parts[1].strip()
        if doc_type in ("code/auto", "code/*") or (cat == "code" and scn in ("auto", "*", None, "")):
            resolved_scn = resolve_code_scenario_by_ext(rel_path, taxonomy)
            if not resolved_scn:
                continue
            return {
                **mapping,
                "category": "code",
                "scenario": resolved_scn,
                "doc_type": f"code/{resolved_scn}",
            }
        if cat and scn and (not mapping.get("category") or not mapping.get("scenario")):
            return {**mapping, "category": cat, "scenario": scn}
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
    pats = patterns or DEFAULT_NORMALIZE_PATTERNS
    changed = True
    while changed:
        changed = False
        for pat in pats:
            new_stem = re.sub(pat, "", stem)
            if new_stem != stem:
                stem = new_stem
                changed = True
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
    return root / "kb" / "sources" / "staging" / doc_id


def resolve_parser_name(
    taxonomy: dict[str, Any],
    category: str,
    scenario: str,
    file_path: str,
) -> str:
    """Resolve parser name from taxonomy.yaml parsers[].formats or fallback parser."""
    scn_cfg = (
        (taxonomy.get("categories") or {})
        .get(category, {})
        .get("scenarios", {})
        .get(scenario, {})
    )
    ext = Path(file_path).suffix.lower()
    for entry in scn_cfg.get("parsers") or []:
        if not isinstance(entry, dict):
            continue
        formats = [str(f).lower() if str(f).startswith(".") else f".{str(f).lower()}" for f in (entry.get("formats") or [])]
        if ext in formats and entry.get("parser"):
            return str(entry["parser"])
    if scn_cfg.get("parser"):
        return str(scn_cfg["parser"])
    # Fallback by extension for code category
    if category == "code":
        ext_map = {
            ".java": "code_java",
            ".py": "code_python",
            ".sql": "code_sql",
            ".sh": "code_shell",
            ".bash": "code_shell",
            ".pkg": "code_pkg_prc",
            ".prc": "code_pkg_prc",
            **{ext_item: "code_js_ts" for ext_item in JS_TS_EXTENSIONS},
        }
        if ext in ext_map:
            return ext_map[ext]
        if ext in GENERIC_CODE_EXT_LANG:
            return "code_generic"
    return "text"


def compute_pipeline_version(
    root: Path,
    *,
    category: str,
    scenario: str,
    parser_name: str,
    taxonomy: dict[str, Any],
    cli_version: str,
) -> str:
    """Compute deterministic pipeline_version from parser, template, and workspace rules."""
    scn_cfg = (
        (taxonomy.get("categories") or {})
        .get(category, {})
        .get("scenarios", {})
        .get(scenario, {})
    )
    template_rel = scn_cfg.get("template") or ""
    template_bytes = b""
    if template_rel:
        for cand in (
            root / "rules" / template_rel,
            root / "rules" / "templates" / Path(template_rel).name,
            Path(__file__).resolve().parent.parent / "resources" / "templates" / Path(template_rel).name,
        ):
            if cand.is_file():
                template_bytes = cand.read_bytes()
                break

    h = hashlib.sha256()
    h.update(cli_version.encode("utf-8"))
    h.update(b"|")
    h.update(f"{category}/{scenario}:{parser_name}".encode("utf-8"))
    h.update(b"|")
    h.update(template_bytes)
    for rule_name in ("taxonomy.yaml", "meta.schema.json"):
        rp = root / "rules" / rule_name
        if rp.is_file():
            h.update(b"|")
            h.update(rp.read_bytes())
    return f"{cli_version}+{h.hexdigest()[:12]}"
