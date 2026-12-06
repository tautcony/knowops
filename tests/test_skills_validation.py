"""Validate workspace and packaged skills."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGED_SKILLS = REPO_ROOT / "kb_cli" / "resources" / "skills"

GOVERNANCE_SKILLS = [
    "gov-sync",
    "gov-ingest",
    "gov-normalize",
    "gov-meta",
    "gov-validate",
    "gov-index",
]

AGENT_SKILLS = [
    "kb-browse",
    "kb-search",
    "kb-codegraph",
    "kb-fetch",
    "kb-expand",
    "kb-analyze",
]

VALID_CLI_COMMANDS = {
    "init",
    "source list",
    "source add",
    "source status",
    "sync",
    "ingest",
    "normalize",
    "meta",
    "merge",
    "review",
    "validate",
    "index",
    "pipeline run",
    "browse",
    "search",
    "graph",
    "fetch",
    "expand",
    "codegraph",
    "tags list",
    "tags facets",
}


def _parse_skill(skill_path: Path) -> tuple[dict, str]:
    text = skill_path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, flags=re.DOTALL)
    assert m is not None, f"{skill_path} missing valid YAML frontmatter"
    fm = yaml.safe_load(m.group(1))
    assert isinstance(fm, dict), f"{skill_path} frontmatter must be a mapping"
    return fm, m.group(2)


@pytest.mark.parametrize(
    ("group", "name"),
    [("governance", s) for s in GOVERNANCE_SKILLS] + [("agent", s) for s in AGENT_SKILLS],
)
def test_skill_frontmatter_and_cli_examples(group: str, name: str) -> None:
    skill_root = PACKAGED_SKILLS if group == "agent" else REPO_ROOT / "skills"
    skill_path = skill_root / group / name / "SKILL.md"
    assert skill_path.is_file(), f"Missing skill file: {skill_path}"

    fm, body = _parse_skill(skill_path)
    assert fm.get("name") == name
    assert isinstance(fm.get("description"), str) and len(fm["description"].strip()) > 10
    assert fm.get("allowed-tools") == "Bash(kb-cli:*)"

    # Every skill must show kb-cli --json usage
    assert "--json" in body

    # Extract fenced bash command lines and verify subcommands exist in kb-cli
    for block in re.findall(r"```bash\n(.*?)```", body, flags=re.DOTALL):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if not line.startswith("kb-cli "):
                continue
            tokens = line.split()[1:]
            assert tokens, f"Empty kb-cli invocation in {skill_path}"
            if tokens[0] in ("source", "pipeline", "tags") and len(tokens) >= 2:
                cmd = f"{tokens[0]} {tokens[1]}"
            else:
                cmd = tokens[0]
            assert cmd in VALID_CLI_COMMANDS, f"Unknown command '{cmd}' in {skill_path}: {line}"


def test_governance_skills_requirements() -> None:
    gov_dir = REPO_ROOT / "skills" / "governance"

    ingest_body = (gov_dir / "gov-ingest" / "SKILL.md").read_text(encoding="utf-8")
    for kw in ("codegraph_enabled", "code_java", "code_sql", "code_shell", "code_pkg_prc", "<REDACTED:TYPE>"):
        assert kw in ingest_body

    norm_body = (gov_dir / "gov-normalize" / "SKILL.md").read_text(encoding="utf-8")
    assert "extract submit" in norm_body
    assert "--with-llm" in norm_body

    meta_body = (gov_dir / "gov-meta" / "SKILL.md").read_text(encoding="utf-8")
    for kw in ("curated", "lock_human_edits", ".proposed", "needs_review", "extract submit", "--with-llm", "3"):
        assert kw in meta_body

    val_body = (gov_dir / "gov-validate" / "SKILL.md").read_text(encoding="utf-8")
    for kw in ("reports/validation-report.json", "2", "taxonomy_invalid_pair", "redaction_leak"):
        assert kw in val_body

    idx_body = (gov_dir / "gov-index" / "SKILL.md").read_text(encoding="utf-8")
    for kw in ("--rebuild", "catalog.json", "generation_id", "2", "3"):
        assert kw in idx_body


@pytest.mark.parametrize("name", AGENT_SKILLS)
def test_agent_skills_readonly_constraints(name: str) -> None:
    body = (PACKAGED_SKILLS / "agent" / name / "SKILL.md").read_text(encoding="utf-8")
    assert "kb/sources/archive/" in body
    for forbidden_verb in ("sync", "ingest", "normalize", "meta", "index", "merge", "review"):
        assert forbidden_verb in body


@pytest.mark.parametrize("name", ["kb-browse", "kb-search", "kb-analyze"])
def test_perspective_tag_guidance_in_agent_skills(name: str) -> None:
    body = (PACKAGED_SKILLS / "agent" / name / "SKILL.md").read_text(encoding="utf-8")
    assert "tags list" in body
    assert "tags facets" in body
    assert "tags retag" in body  # documented as forbidden
    assert "--preset" in body
    assert "--tag-mode" in body


def test_agent_skill_path_points_to_packaged_directory() -> None:
    assert (REPO_ROOT / "skills" / "agent").samefile(PACKAGED_SKILLS / "agent")


def test_taxonomy_contract_copies_match_packaged_resource() -> None:
    canonical = (REPO_ROOT / "kb_cli" / "resources" / "contracts" / "taxonomy.yaml").read_bytes()
    assert (REPO_ROOT / "rules" / "taxonomy.yaml").read_bytes() == canonical
    assert (REPO_ROOT / "doc" / "contracts" / "taxonomy.yaml").read_bytes() == canonical


@pytest.mark.parametrize("name", ["extract-project-knowledge", "verify-source-evidence"])
def test_extraction_skill_frontmatter(name: str) -> None:
    frontmatter, _ = _parse_skill(PACKAGED_SKILLS / "extraction" / name / "SKILL.md")
    assert frontmatter["name"] == name
    assert isinstance(frontmatter["description"], str) and frontmatter["description"].strip()


def test_kb_fetch_and_analyze_disciplines() -> None:
    fetch_body = (PACKAGED_SKILLS / "agent" / "kb-fetch" / "SKILL.md").read_text(encoding="utf-8")
    assert "--revision" in fetch_body
    assert "REVISION_MISMATCH" in fetch_body

    analyze_body = (PACKAGED_SKILLS / "agent" / "kb-analyze" / "SKILL.md").read_text(encoding="utf-8")
    # 6 mandatory disciplines & key tokens
    for token in (
        "禁止凭摘要下结论",
        "回核",
        "kb-codegraph",
        "unresolved",
        "shared_entity_candidates",
        "--revision",
        "REVISION_MISMATCH",
        "[待审核]",
        "curated.notes",
        "degraded_sources",
        "failed_count",
        "unsupported_count",
        "last_error",
    ):
        assert token in analyze_body, f"Missing '{token}' in kb-analyze/SKILL.md"

    # 4-part standard answer structure
    for section in ("结论摘要", "详细分析与证据链", "引用来源清单", "缺口或待确认项"):
        assert section in analyze_body, f"Missing answer section '{section}' in kb-analyze/SKILL.md"
