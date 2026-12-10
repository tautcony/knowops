"""Release and update read-only Agent query skills and AGENTS.md managed block."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

AGENTS_START = "<!-- KB-CLI:START -->"
AGENTS_END = "<!-- KB-CLI:END -->"
DEFAULT_SKILLS_DIR = ".agents/skills"
READ_ONLY_QUERY_COMMANDS = ("browse", "search", "graph", "ast", "fetch", "expand", "tags list", "tags facets", "source status")


def builtin_agent_skills_root() -> Path:
    """Return the packaged directory containing read-only Agent query skills."""
    return Path(__file__).resolve().parent.parent / "resources" / "skills" / "agent"


def list_packaged_agent_skills() -> list[Path]:
    """List packaged read-only Agent query skill directories (never governance or extraction)."""
    sroot = builtin_agent_skills_root()
    if not sroot.is_dir():
        return []
    return [
        d for d in sorted(sroot.iterdir())
        if d.is_dir() and (d / "SKILL.md").is_file()
    ]


def render_agents_block(skills_dir: str = DEFAULT_SKILLS_DIR, *, kb_root: Path | None = None) -> str:
    """Render the managed AGENTS.md section for user Agents querying the knowledge base."""
    norm_dir = skills_dir.rstrip("/")
    query_commands = ", ".join(f"`{command}`" for command in READ_ONLY_QUERY_COMMANDS)
    kb_hint = f" (bound to `{kb_root.resolve()}`)" if kb_root is not None else ""
    return (
        f"{AGENTS_START}\n"
        "## Knowledge Base Query Instructions (`kb-cli`)\n\n"
        "When answering questions about this project's architecture, codebase, specs, operations, or troubleshooting:\n\n"
        f"- **Use read-only `kb-cli` Agent skills** installed under `{norm_dir}/`:\n"
        "  - `kb-analyze` (orchestrated progressive retrieval & 4-part evidence-backed answers)\n"
        "  - `kb-browse`, `kb-search`, `kb-ast`, `kb-fetch`, `kb-expand`\n"
        f"- **MCP**: When the `kb-cli` MCP server is connected to this workspace{kb_hint}, its tools can run the same read-only queries using the advertised parameters.\n"
        f"- **Read-only boundary**: Only invoke read-only `kb-cli` commands ({query_commands}).\n"
        "- **Forbidden**: Never read `sources/archive/` (or legacy `kb/sources/archive/`) or invoke write/governance commands (`init`, `sync`, `ingest`, `normalize`, `meta`, `index`, `merge`, `review`, `update`, `tags retag`, `extract`, `pipeline run`).\n"
        f"{AGENTS_END}"
    )


def release_agent_skills(
    root: Path,
    *,
    skills_dir: str = DEFAULT_SKILLS_DIR,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Release or update read-only Agent query skills into `<root>/<skills_dir>/`."""
    target_root = root / skills_dir
    target_root.mkdir(parents=True, exist_ok=True)

    released: list[str] = []
    updated: list[str] = []
    preserved: list[str] = []

    for src_dir in list_packaged_agent_skills():
        skill_name = src_dir.name
        dst_dir = target_root / skill_name
        src_md = (src_dir / "SKILL.md").read_text(encoding="utf-8")
        dst_md_path = dst_dir / "SKILL.md"

        if not dst_md_path.is_file():
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_dir / "SKILL.md", dst_md_path)
            released.append(f"{skills_dir.rstrip('/')}/{skill_name}/SKILL.md")
        elif overwrite:
            existing_md = dst_md_path.read_text(encoding="utf-8")
            if existing_md != src_md:
                shutil.copy2(src_dir / "SKILL.md", dst_md_path)
                updated.append(f"{skills_dir.rstrip('/')}/{skill_name}/SKILL.md")
            else:
                preserved.append(f"{skills_dir.rstrip('/')}/{skill_name}/SKILL.md")
        else:
            preserved.append(f"{skills_dir.rstrip('/')}/{skill_name}/SKILL.md")

    return {
        "skills_dir": skills_dir,
        "released": released,
        "updated": updated,
        "preserved": preserved,
    }


def sync_agents_md(
    root: Path,
    *,
    skills_dir: str = DEFAULT_SKILLS_DIR,
    kb_root: Path | None = None,
) -> str:
    """Idempotently create or update the `<!-- KB-CLI:START/END -->` block in `<root>/AGENTS.md`."""
    agents_path = root / "AGENTS.md"
    block = render_agents_block(skills_dir, kb_root=kb_root)

    if not agents_path.is_file():
        agents_path.write_text(f"# Project Agent Instructions\n\n{block}\n", encoding="utf-8")
        return "created"

    content = agents_path.read_text(encoding="utf-8")
    managed = re.search(
        rf"^{re.escape(AGENTS_START)}$.*?^{re.escape(AGENTS_END)}$",
        content,
        flags=re.MULTILINE | re.DOTALL,
    )
    if managed:
        new_content = content[:managed.start()] + block + content[managed.end():]
        if new_content == content:
            return "unchanged"
        agents_path.write_text(new_content, encoding="utf-8")
        return "updated"

    sep = "\n\n" if content.strip() else ""
    agents_path.write_text(content.rstrip() + sep + block + "\n", encoding="utf-8")
    return "appended"
