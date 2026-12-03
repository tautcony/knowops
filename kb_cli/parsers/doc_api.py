"""API specification parser for OpenAPI/Swagger (JSON/YAML) and tabular/Markdown API docs."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from kb_cli.core.doc_utils import sha256_text
from kb_cli.core.redact import redact_text
from kb_cli.parsers.base import BaseParser, clamp_summary
from kb_cli.parsers.models import ParsedUnit, ParserContext

_ERROR_CODE_RE = re.compile(r"\b[A-Z]{2,6}[-_][A-Z0-9_-]{2,}\b")


def _render_openapi_markdown(spec: dict[str, Any], rel_path: str) -> tuple[str, str, str, list[str]]:
    info = spec.get("info") or {}
    title = str(info.get("title") or Path(rel_path).stem).strip()
    version = str(info.get("version") or "1.0.0")
    desc = str(info.get("description") or "").strip()

    lines: list[str] = [
        "## 1. 接口概览",
        "",
        f"- **API 标题**：{title}",
        f"- **版本**：`{version}`",
    ]
    if desc:
        lines.append(f"- **说明**：{desc}")

    servers = spec.get("servers") or []
    if servers and isinstance(servers, list):
        urls = [str(s.get("url")) for s in servers if isinstance(s, dict) and s.get("url")]
        if urls:
            lines.append(f"- **服务地址**：{', '.join(f'`{u}`' for u in urls)}")
    elif spec.get("basePath"):
        lines.append(f"- **BasePath**：`{spec['basePath']}`")

    lines.extend(["", "## 2. 接口明细", "", "| 方法 | 路径 | 摘要 | 操作ID |", "|---|---|---|---|"])

    entities: list[str] = []
    paths = spec.get("paths") or {}
    endpoint_details: list[str] = []
    http_methods = ("get", "post", "put", "delete", "patch", "options", "head")

    for path_str, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        entities.append(path_str)
        for method in http_methods:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            op_id = str(op.get("operationId") or "-")
            summary = str(op.get("summary") or op.get("description") or "-").replace("\n", " ").replace("|", "\\|")
            lines.append(f"| `{method.upper()}` | `{path_str}` | {summary} | `{op_id}` |")

            endpoint_details.append(f"### {method.upper()} `{path_str}`")
            endpoint_details.append("")
            if op.get("summary"):
                endpoint_details.append(f"- **摘要**：{op['summary']}")
            params = op.get("parameters") or []
            if params:
                endpoint_details.append("- **请求参数**：")
                for p in params:
                    if isinstance(p, dict):
                        pname = p.get("name", "")
                        pin = p.get("in", "")
                        req = "必填" if p.get("required") else "可选"
                        endpoint_details.append(f"  - `{pname}` (`{pin}`, {req}): {p.get('description', '')}")
            responses = op.get("responses") or {}
            if responses:
                endpoint_details.append("- **响应定义**：")
                for code, rdef in responses.items():
                    rdesc = rdef.get("description", "") if isinstance(rdef, dict) else ""
                    endpoint_details.append(f"  - `{code}`: {rdesc}")
            endpoint_details.append("")

    if not paths:
        lines.append("| - | - | 无路径定义 | - |")

    if endpoint_details:
        lines.extend(["", "## 3. 端点详情", "", *endpoint_details])

    schemas = ((spec.get("components") or {}).get("schemas") or spec.get("definitions") or {})
    if isinstance(schemas, dict) and schemas:
        lines.extend(["## 4. 数据模型", ""])
        for sname, sdef in schemas.items():
            entities.append(sname)
            props = (sdef.get("properties") or {}) if isinstance(sdef, dict) else {}
            req_fields = set((sdef.get("required") or []) if isinstance(sdef, dict) else [])
            lines.append(f"### `{sname}`")
            lines.append("")
            if props:
                lines.extend(["| 字段 | 类型 | 必填 | 说明 |", "|---|---|---|---|"])
                for fname, fdef in props.items():
                    ftype = fdef.get("type", "object") if isinstance(fdef, dict) else "any"
                    fdesc = str(fdef.get("description", "") if isinstance(fdef, dict) else "").replace("|", "\\|")
                    lines.append(f"| `{fname}` | `{ftype}` | {'是' if fname in req_fields else '否'} | {fdesc} |")
                lines.append("")

    md = "\n".join(lines)
    entities.extend(_ERROR_CODE_RE.findall(md))
    summary_text = clamp_summary(desc or f"OpenAPI {version} specification {title} with {len(paths)} path(s)")
    return title, summary_text, md, list(dict.fromkeys(entities))[:40]


class DocApiParser(BaseParser):
    """Parse OpenAPI/Swagger JSON/YAML and tabular/Markdown API docs."""

    name = "doc_api"
    supported_extensions = (".json", ".yaml", ".yml", ".md", ".txt", ".csv")

    def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        ext = raw_path.suffix.lower()
        rel_path = context.rel_path or raw_path.name

        spec: dict[str, Any] | None = None
        if ext == ".json":
            try:
                loaded = json.loads(raw_text)
                if isinstance(loaded, dict) and ("openapi" in loaded or "swagger" in loaded or "paths" in loaded):
                    spec = loaded
            except Exception:
                spec = None
        elif ext in (".yaml", ".yml"):
            try:
                loaded = yaml.safe_load(raw_text)
                if isinstance(loaded, dict) and ("openapi" in loaded or "swagger" in loaded or "paths" in loaded):
                    spec = loaded
            except Exception:
                spec = None

        if spec is not None:
            title, summary, md, entities = _render_openapi_markdown(spec, rel_path)
            redacted, redactions = redact_text(md)
            return [
                ParsedUnit(
                    sub_key=None,
                    title=title[:180],
                    summary=summary,
                    markdown_body=redacted,
                    content_hash=sha256_text(raw_text),
                    tags=[context.category, context.scenario, "openapi"],
                    entities=entities,
                    extra={"redacted_count": redactions},
                )
            ]

        # Fallback: Markdown / text / CSV API doc
        redacted, redactions = redact_text(raw_text)
        title = raw_path.stem.replace("_", " ").replace("-", " ").strip() or raw_path.name
        for line in redacted.splitlines():
            m = re.match(r"^#\s+(.+)$", line.strip())
            if m:
                title = m.group(1).strip()
                break
        if ext != ".md":
            body = f"## 1. 接口定义原文\n\n```{ext.lstrip('.') or 'text'}\n{redacted.rstrip()}\n```\n"
        else:
            body = redacted
        return [
            ParsedUnit(
                sub_key=None,
                title=title[:180],
                summary=clamp_summary(redacted[:240], fallback=f"API document {rel_path}"),
                markdown_body=body,
                content_hash=sha256_text(raw_text),
                tags=[context.category, context.scenario, "api"],
                entities=list(dict.fromkeys(_ERROR_CODE_RE.findall(redacted)))[:30],
                extra={"redacted_count": redactions},
            )
        ]
