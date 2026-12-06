"""Shared Markdown rendering and unit-key helpers for parsers."""

from __future__ import annotations

import re
from typing import Sequence


def slugify_unit_key(
    text: str,
    index: int,
    *,
    fallback_prefix: str = "unit",
    allow_underscore: bool = False,
    max_length: int = 40,
) -> str:
    """Convert a heading or sheet name into a stable, filesystem-safe unit key."""
    pattern = r"[^a-z0-9_-]+" if allow_underscore else r"[^a-z0-9]+"
    slug = re.sub(pattern, "-", text.strip().lower()).strip("-")
    if not slug:
        slug = f"{fallback_prefix}-{index}"
    return slug[:max_length]


def table_rows_to_markdown_lines(
    rows: Sequence[Sequence[object]],
    *,
    skip_empty_rows: bool = False,
) -> list[str]:
    """Render tabular rows as GitHub-flavored Markdown table lines."""
    if skip_empty_rows:
        filtered = [list(r) for r in rows if any(str(c or "").strip() for c in r)]
    else:
        filtered = [list(r) for r in rows]
    if not filtered:
        return []
    width = max(len(r) for r in filtered)
    norm_rows = [
        [
            str(c if c is not None else "").strip().replace("|", "\\|").replace("\n", " ")
            for c in r
        ]
        + [""] * (width - len(r))
        for r in filtered
    ]
    header = "| " + " | ".join(norm_rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * width) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
    return [header, sep, *body]


def rows_to_markdown(
    rows: Sequence[Sequence[object]],
    *,
    skip_empty_rows: bool = True,
) -> str:
    """Render tabular rows as a single Markdown table string."""
    lines = table_rows_to_markdown_lines(rows, skip_empty_rows=skip_empty_rows)
    return "\n".join(lines)
