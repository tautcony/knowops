"""Configuration and environment variable key-value parser."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from kb_cli.core.doc_utils import sha256_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.models import ParsedUnit, ParserContext

_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|pwd|secret|token|api_key|access_key|private_key|secret_key|credential)",
    re.IGNORECASE,
)


def _flatten_mapping(data: Any, prefix: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(data, dict):
        for k, v in data.items():
            full_k = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                items.extend(_flatten_mapping(v, full_k))
            else:
                items.append((full_k, "" if v is None else str(v)))
    elif isinstance(data, list):
        for idx, v in enumerate(data):
            full_k = f"{prefix}[{idx}]"
            if isinstance(v, (dict, list)):
                items.extend(_flatten_mapping(v, full_k))
            else:
                items.append((full_k, "" if v is None else str(v)))
    return items


class ConfigKvParser(BaseParser):
    """Parse .properties, .env, .ini, .conf, .yaml, .yml, .json, .xml, .toml config files."""

    name = "config_kv"
    supported_extensions = (".properties", ".env", ".ini", ".conf", ".yaml", ".yml", ".json", ".xml", ".toml", ".txt")
    extension_languages = {
        ".properties": "properties",
        ".env": "properties",
        ".ini": "ini",
        ".conf": "text",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".json": "json",
        ".xml": "xml",
        ".toml": "toml",
        ".txt": "text",
    }

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        ext = raw_path.suffix.lower()
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name

        pairs: list[tuple[str, str]] = []
        if ext == ".json":
            try:
                loaded = json.loads(raw_text)
                pairs = _flatten_mapping(loaded)
            except Exception:
                pairs = []
        elif ext in (".yaml", ".yml"):
            try:
                loaded = yaml.safe_load(raw_text)
                pairs = _flatten_mapping(loaded)
            except Exception:
                pairs = []
        elif ext in (".properties", ".env", ".ini", ".conf", ".toml", ".txt"):
            for ln in raw_text.splitlines():
                stripped = ln.strip()
                if not stripped or stripped.startswith(("#", ";", "[")):
                    continue
                if "=" in stripped:
                    k, v = stripped.split("=", 1)
                    pairs.append((k.strip(), v.strip()))
                elif ":" in stripped and ext != ".properties":
                    k, v = stripped.split(":", 1)
                    pairs.append((k.strip(), v.strip()))

        entities = list(dict.fromkeys(k for k, _ in pairs if k))[:50]
        md_lines = [
            "## 1. 配置概览",
            "",
            f"- **所属分类**：`{context.category} / {context.scenario}`",
            f"- **源文件**：`{context.rel_path or raw_path.name}`",
            f"- **配置项数量**：{len(pairs)}",
            "",
            "## 2. 配置明细",
            "",
        ]
        if pairs:
            md_lines.extend(["| 配置键 | 值 |", "|---|---|"])
            for k, v in pairs[:200]:
                display_v = "<REDACTED:SECRET>" if _SECRET_KEY_RE.search(k) else v
                safe_v = display_v.replace("|", "\\|").replace("\n", " ")
                md_lines.append(f"| `{k}` | `{safe_v}` |")
            md_lines.append("")

        lang = ext.lstrip(".") or "text"
        if lang in ("properties", "env", "ini", "conf"):
            lang = "properties"
        md_lines.extend(["### 2.1 脱敏原文", "", f"```{lang}", raw_text.rstrip(), "```", ""])

        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=clamp_summary(f"{title}: {len(pairs)} configuration key(s) extracted"),
                content="\n".join(md_lines),
                content_hash=sha256_text(raw_text),
                content_kind="markdown",
                tags=[context.category, context.scenario, "config"],
                entities=entities,
            )
        ]
