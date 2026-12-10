"""Shared document path, doc_id, glob matching, and hashing utilities."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from datetime import datetime, timezone
from glob import escape
from pathlib import Path, PurePosixPath
from typing import Any

def _entry_formats(entry: dict[str, Any]) -> list[str]:
    """Resolve normalized extensions for a taxonomy parsers[] entry."""
    explicit = entry.get("formats") or []
    if explicit:
        return [
            str(f).lower() if str(f).startswith(".") else f".{str(f).lower()}"
            for f in explicit
        ]
    parser_name = entry.get("parser")
    if parser_name:
        from kb_cli.parsers import ensure_builtin_parsers_registered, get_parser

        ensure_builtin_parsers_registered()
        parser = get_parser(str(parser_name))
        if parser is not None:
            return [
                str(f).lower() if str(f).startswith(".") else f".{str(f).lower()}"
                for f in parser.supported_extensions
            ]
    return []


def is_supported_extension(
    ext: str,
    taxonomy: dict[str, Any] | None = None,
    category: str | None = None,
    scenario: str | None = None,
) -> bool:
    """Check whether file extension is supported by taxonomy parsers[] or registered parsers."""
    norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}" if ext else ""
    if not norm:
        return False
    from kb_cli.parsers import ensure_builtin_parsers_registered, list_registered_parsers

    ensure_builtin_parsers_registered()
    if taxonomy and category and scenario:
        scn_cfg = (
            (taxonomy.get("categories") or {})
            .get(category, {})
            .get("scenarios", {})
            .get(scenario, {})
        )
        entries = scn_cfg.get("parsers") or []
        if entries:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if norm in _entry_formats(entry):
                    return True
            return False
    for parser in list_registered_parsers().values():
        if norm in {f.lower() for f in parser.supported_extensions}:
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
    """Resolve a code scenario under categories.code from file extension via taxonomy parsers[]."""
    ext = Path(rel_path).suffix.lower()
    if not ext:
        return None
    code_scenarios = ((taxonomy or {}).get("categories") or {}).get("code", {}).get("scenarios") or {}

    # 1. Check explicit scenario parsers[] in taxonomy (excluding general/auto/*)
    for scn_key, scn_cfg in code_scenarios.items():
        if scn_key in ("general", "auto", "*"):
            continue
        for entry in (scn_cfg or {}).get("parsers") or []:
            if not isinstance(entry, dict):
                continue
            if ext in _entry_formats(entry):
                return scn_key

    # 2. Check fallback general/other code scenarios in taxonomy
    for fallback_key in ("general", "other"):
        scn_cfg = code_scenarios.get(fallback_key)
        if not isinstance(scn_cfg, dict):
            continue
        for entry in scn_cfg.get("parsers") or []:
            if not isinstance(entry, dict):
                continue
            if ext in _entry_formats(entry):
                return fallback_key
    return None


def matches_any_glob(rel_path: str, patterns: list[str] | tuple[str, ...] | None) -> bool:
    """Return True if rel_path matches any glob pattern in patterns."""
    if not patterns:
        return False
    for pat in patterns:
        p = str(pat or "").strip()
        if p and match_glob(rel_path, p):
            return True
    return False


def _gitignore_line_to_globs(line: str) -> list[str]:
    """Convert a single .gitignore pattern into match_glob-compatible POSIX patterns."""
    raw = line.strip()
    if not raw or raw.startswith("#") or raw.startswith("!"):
        return []
    anchored = raw.startswith("/")
    is_dir = raw.endswith("/")
    pat = raw.strip("/")
    if not pat:
        return []
    out: list[str] = []
    if anchored or "/" in pat:
        out.append(f"{pat}/**" if is_dir else pat)
        if is_dir:
            out.append(pat)
    else:
        out.append(pat)
        out.append(f"**/{pat}")
        out.append(f"{pat}/**")
        out.append(f"**/{pat}/**")
    return out


def find_gitignored_paths(base_dir: Path, rel_paths: list[str]) -> set[str]:
    """Return subset of rel_paths ignored by .gitignore (via git check-ignore or .gitignore fallback)."""
    if not rel_paths or not base_dir.is_dir():
        return set()
    if shutil.which("git") is not None:
        check_repo = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if check_repo.returncode == 0:
            proc = subprocess.run(
                ["git", "check-ignore", "--stdin"],
                cwd=str(base_dir),
                input="\n".join(rel_paths) + "\n",
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode in (0, 1):
                return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    gitignore_path = base_dir / ".gitignore"
    if not gitignore_path.is_file():
        return set()
    globs: list[str] = []
    for line in gitignore_path.read_text(encoding="utf-8", errors="replace").splitlines():
        globs.extend(_gitignore_line_to_globs(line))
    if not globs:
        return set()
    return {rp for rp in rel_paths if matches_any_glob(rp, globs)}


def resolve_git_source_location(
    root: Path, meta: dict[str, Any], *, allow_archive: bool = True
) -> tuple[list[Path], str, str] | None:
    """Resolve candidate local git repos, commit SHA, and repo-relative file path for a doc.

    Enforces the archive boundary when ``allow_archive`` is False.
    """
    src = meta.get("source") or {}
    if src.get("source_type") != "git":
        return None
    git_info = src.get("git") or {}
    commit_sha = str(git_info.get("commit_sha") or "").strip()
    file_path = str(git_info.get("file_path") or "").strip().lstrip("/")
    if not commit_sha or not file_path:
        return None

    repo_url = str(git_info.get("repo_url") or "").strip()
    source_id = str(src.get("source_id") or "").strip()
    raw_path_str = str(src.get("raw_path") or "").strip()
    from kb_cli.core.paths import archive_dir as kb_archive_dir, git_sources_dir

    archive_dir = kb_archive_dir(root).resolve() if not allow_archive else None

    candidate_repos: list[Path] = []
    if repo_url:
        rp = Path(repo_url)
        if rp.is_dir():
            candidate_repos.append(rp)
    if source_id:
        cloned = git_sources_dir(root) / source_id
        if cloned.is_dir():
            candidate_repos.append(cloned)
    if raw_path_str:
        p = Path(raw_path_str)
        if p.parent.is_dir():
            candidate_repos.append(p.parent)

    allowed: list[Path] = []
    for repo_cand in candidate_repos:
        if archive_dir is not None and repo_cand.resolve().is_relative_to(archive_dir):
            continue
        allowed.append(repo_cand)
    if not allowed:
        return None
    return allowed, commit_sha, file_path


def read_source_code_for_meta(
    root: Path, meta: dict[str, Any], *, allow_archive: bool = True
) -> tuple[str | None, str]:
    """Read exact source code for a document, preferring git show <commit_sha>:./<file_path> over raw_path.

    Returns (source_text_or_None, origin_label).
    """
    src = meta.get("source") or {}
    git_info = src.get("git") or {}
    raw_path_str = str(src.get("raw_path") or "").strip()
    from kb_cli.core.paths import archive_dir as kb_archive_dir

    commit_sha = str(git_info.get("commit_sha") or "").strip()
    archive_dir = kb_archive_dir(root).resolve() if not allow_archive else None

    git_loc = resolve_git_source_location(root, meta, allow_archive=allow_archive) if shutil.which("git") else None
    if git_loc is not None:
        candidate_repos, sha, file_path = git_loc
        for repo_cand in candidate_repos:
            for git_spec in (f"{sha}:./{file_path}", f"{sha}:{file_path}"):
                proc = subprocess.run(
                    ["git", "show", git_spec],
                    cwd=str(repo_cand),
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0:
                    return proc.stdout.decode("utf-8", errors="replace"), f"git:{sha[:10]}:{file_path}"

    if raw_path_str:
        raw_p = Path(raw_path_str)
        if not raw_p.is_absolute():
            raw_p = root / raw_p
        if archive_dir is not None and raw_p.resolve().is_relative_to(archive_dir):
            return None, raw_path_str
        if raw_p.is_file():
            data = raw_p.read_bytes()
            decoded = data.decode("utf-8", errors="replace")
            normalized = decoded.replace("\r\n", "\n").replace("\r", "\n")
            expected_hash = src.get("content_hash")
            if expected_hash and (meta.get("category") == "code" or commit_sha):
                if expected_hash not in (sha256_bytes(data), sha256_text(normalized)):
                    return None, raw_path_str
            return normalized, str(raw_p)

    return None, raw_path_str or ""


def match_path_mapping(
    rel_path: str,
    path_mappings: list[dict[str, Any]],
    taxonomy: dict[str, Any] | None = None,
    exclude: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    if matches_any_glob(rel_path, exclude):
        return None
    for mapping in path_mappings:
        glob_pat = mapping.get("glob")
        if not glob_pat or not match_glob(rel_path, glob_pat):
            continue
        if matches_any_glob(rel_path, mapping.get("exclude")):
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
    from kb_cli.core.paths import doc_dir_for

    return doc_dir_for(root, category, scenario, doc_id)


def find_doc_dir(root: Path, doc_id: str) -> Path | None:
    from kb_cli.core.paths import docs_dir

    docs_root = docs_dir(root)
    if not doc_id or Path(doc_id).name != doc_id or doc_id == ".." or not docs_root.is_dir():
        return None
    literal_id = escape(doc_id)
    for meta_path in docs_root.glob(f"*/*/{literal_id}/doc.meta.json"):
        return meta_path.parent
    for md_path in docs_root.glob(f"*/*/{literal_id}/doc.md"):
        return md_path.parent
    return None


def staging_dir(root: Path, doc_id: str) -> Path:
    from kb_cli.core.paths import staging_dir as kb_staging_dir

    return kb_staging_dir(root) / doc_id


def resolve_parser_name(
    taxonomy: dict[str, Any],
    category: str,
    scenario: str,
    file_path: str,
) -> str:
    """Resolve parser name from taxonomy.yaml parsers[] or registered parser fallback."""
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
        if ext in _entry_formats(entry) and entry.get("parser"):
            return str(entry["parser"])
    if category == "code" and ext:
        from kb_cli.parsers import ensure_builtin_parsers_registered, list_registered_parsers

        ensure_builtin_parsers_registered()
        for parser in list_registered_parsers().values():
            if parser.name.startswith("code_") and ext in {f.lower() for f in parser.supported_extensions}:
                return parser.name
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
    taxonomy_path = root / "rules" / "taxonomy.yaml"
    if taxonomy_path.is_file():
        h.update(b"|")
        h.update(taxonomy_path.read_bytes())
    bundled_schema = Path(__file__).resolve().parent.parent / "resources" / "contracts" / "meta.schema.json"
    if bundled_schema.is_file():
        h.update(b"|")
        h.update(bundled_schema.read_bytes())
    return f"{cli_version}+{h.hexdigest()[:12]}"
