"""Reference evidence selection, freezing, provenance, and version checks for extraction jobs."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from kb_cli.core.doc_utils import find_doc_dir
from kb_cli.core.extraction.state import compute_base_fingerprint, strip_extraction_section
from kb_cli.core.redact import redact_text

REFERENCE_MODE_AUTO = "auto"
REFERENCE_MODE_EXPLICIT = "explicit"
REFERENCE_MODE_LEGACY = "legacy"

AUTO_REFERENCE_LIMIT = 5
AUTO_REFERENCE_BUDGET_BYTES = 256 * 1024
MIN_ANCHOR_LEN = 4
PENDING_REFERENCE_DIR = "inputs/pending"

_MANIFEST_NAME = "manifest.json"


class LeaseLostError(RuntimeError):
    """Raised when the worker no longer holds the job lease while publishing evidence."""


@dataclass
class SelectionOutcome:
    """Deterministic outcome of automatic reference selection."""

    status: str  # selected | no_match | index_unavailable
    references: list["SelectedReference"] = field(default_factory=list)
    considered: int = 0
    skipped: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""

    def to_event_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "considered": self.considered,
            "selected": [
                {"doc_id": ref.doc_id, "priority": ref.priority, "anchors": ref.anchors}
                for ref in self.references
            ],
            "skipped": self.skipped,
        }


@dataclass
class SelectedReference:
    """A committed document chosen as reference evidence."""

    doc_id: str
    priority: int
    anchors: list[str]
    base_fingerprint: str
    content_hash: str | None
    revision: int | None
    body_bytes: int
    redacted_body: str
    reason: str = ""
    extraction_output_hash: str | None = None

    @property
    def input_id(self) -> str:
        return f"ref_{self.doc_id}"

    def to_manifest_entry(self, file_rel: str) -> dict[str, Any]:
        return {
            "input_id": self.input_id,
            "doc_id": self.doc_id,
            "role": "reference",
            "content_hash": self.content_hash,
            "revision": self.revision,
            "extraction_output_hash": self.extraction_output_hash,
            "file": file_rel,
            "base_fingerprint": self.base_fingerprint,
            "selection": {"priority": self.priority, "anchors": self.anchors, "reason": self.reason},
        }


def _anchor_in_text(anchor: str, text: str) -> bool:
    needle = anchor.strip().lower()
    return bool(needle) and needle in text.lower()


def _open_index(root: Path) -> Any | None:
    from kb_cli.core.db import index_db_file, open_index_db

    if not index_db_file(root).is_file():
        return None
    try:
        conn, _generation = open_index_db(root)
    except Exception:
        return None
    return conn


def _read_committed_body(ddir: Path) -> tuple[dict[str, Any], str, str] | None:
    meta_path = ddir / "doc.meta.json"
    md_path = ddir / "doc.md"
    if not meta_path.is_file() or not md_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        base_md, _inline = strip_extraction_section(md_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    redacted, _count = redact_text(base_md)
    return meta, base_md, redacted


def _candidate_anchors(conn: Any, doc_id: str) -> dict[str, dict[str, Any]]:
    """Collect candidate doc_ids with the anchors that connect them to ``doc_id``."""
    candidates: dict[str, dict[str, Any]] = {}

    def _add(other_id: str, priority: int, anchor: str, reason: str) -> None:
        if not other_id or other_id == doc_id:
            return
        entry = candidates.setdefault(other_id, {"priority": priority, "anchors": [], "reason": reason})
        if priority < entry["priority"]:
            entry["priority"] = priority
            entry["reason"] = reason
        if anchor and anchor not in entry["anchors"]:
            entry["anchors"].append(anchor)

    # Priority 1: one-hop active metadata/confirmed document relations (either direction).
    doc_node = f"doc:{doc_id}"
    for row in conn.execute(
        """
        SELECT CASE WHEN source_node_id = ? THEN substr(target_node_id, 5) ELSE substr(source_node_id, 5) END AS other_doc_id
        FROM graph_edges
        WHERE effective_state = 'active'
          AND origins_json LIKE '%"metadata"%'
          AND source_node_id LIKE 'doc:%'
          AND target_node_id LIKE 'doc:%'
          AND (source_node_id = ? OR target_node_id = ?)
        """,
        (doc_node, doc_node, doc_node),
    ).fetchall():
        _add(str(row["other_doc_id"]), 1, "", "confirmed relation")

    # Priority 2: exact technical anchors through the entity inverted index.
    for row in conn.execute(
        """
        SELECT e2.doc_id AS other_doc_id, e1.entity AS anchor
        FROM doc_entities e1
        JOIN doc_entities e2 ON e1.entity_lower = e2.entity_lower AND e1.doc_id != e2.doc_id
        WHERE e1.doc_id = ? AND LENGTH(e1.entity) >= ?
        """,
        (doc_id, MIN_ANCHOR_LEN),
    ).fetchall():
        _add(str(row["other_doc_id"]), 2, str(row["anchor"]), "exact anchor")

    # Priority 2: resolved CodeGraph edges between code documents.
    for row in conn.execute(
        """
        SELECT DISTINCT s2.doc_id AS other_doc_id, e.target_name AS anchor
        FROM code_edges e
        JOIN code_symbols s1 ON s1.symbol_id = e.source_symbol_id
        JOIN code_symbols s2 ON s2.symbol_id = e.target_symbol_id
        WHERE e.resolution_status = 'resolved' AND s1.doc_id = ? AND s2.doc_id IS NOT NULL AND s2.doc_id != ?
        """,
        (doc_id, doc_id),
    ).fetchall():
        _add(str(row["other_doc_id"]), 2, str(row["anchor"] or ""), "codegraph edge")

    for row in conn.execute(
        """
        SELECT DISTINCT s1.doc_id AS other_doc_id, e.target_name AS anchor
        FROM code_edges e
        JOIN code_symbols s1 ON s1.symbol_id = e.source_symbol_id
        JOIN code_symbols s2 ON s2.symbol_id = e.target_symbol_id
        WHERE e.resolution_status = 'resolved' AND s2.doc_id = ? AND s1.doc_id != ?
        """,
        (doc_id, doc_id),
    ).fetchall():
        _add(str(row["other_doc_id"]), 2, str(row["anchor"] or ""), "codegraph edge")

    # Priority 3: existing active non-metadata (inferred/markdown/extraction) relations.
    for row in conn.execute(
        """
        SELECT CASE WHEN source_node_id = ? THEN substr(target_node_id, 5) ELSE substr(source_node_id, 5) END AS other_doc_id
        FROM graph_edges
        WHERE effective_state = 'active'
          AND origins_json NOT LIKE '%"metadata"%'
          AND source_node_id LIKE 'doc:%'
          AND target_node_id LIKE 'doc:%'
          AND (source_node_id = ? OR target_node_id = ?)
        """,
        (doc_node, doc_node, doc_node),
    ).fetchall():
        _add(str(row["other_doc_id"]), 3, "", "draft relation")

    return candidates


def select_reference_docs(
    root: Path,
    *,
    doc_id: str,
    limit: int = AUTO_REFERENCE_LIMIT,
    budget_bytes: int = AUTO_REFERENCE_BUDGET_BYTES,
) -> SelectionOutcome:
    """Select a bounded, deterministic set of committed related documents for ``doc_id``."""
    conn = _open_index(root)
    if conn is None:
        return SelectionOutcome(status="index_unavailable", reason="index unavailable")

    try:
        doc_rows = {
            str(row["doc_id"]): dict(row)
            for row in conn.execute("SELECT doc_id, status FROM docs_meta").fetchall()
        }
        if doc_id not in doc_rows:
            return SelectionOutcome(status="no_match", reason="document is not indexed")
        candidates = _candidate_anchors(conn, doc_id)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    ordered = sorted(
        candidates.items(),
        key=lambda item: (item[1]["priority"], -len(item[1]["anchors"]), item[0]),
    )

    selected: list[SelectedReference] = []
    skipped: list[dict[str, Any]] = []
    used_bytes = 0

    for other_id, entry in ordered:
        if len(selected) >= limit:
            skipped.append({"doc_id": other_id, "reason": "limit"})
            continue
        info = doc_rows.get(other_id)
        if info is None:
            skipped.append({"doc_id": other_id, "reason": "not_indexed"})
            continue
        if str(info.get("status") or "") == "deprecated":
            skipped.append({"doc_id": other_id, "reason": "deprecated"})
            continue
        ddir = find_doc_dir(root, other_id)
        if ddir is None:
            skipped.append({"doc_id": other_id, "reason": "not_committed"})
            continue
        loaded = _read_committed_body(ddir)
        if loaded is None:
            skipped.append({"doc_id": other_id, "reason": "not_committed"})
            continue
        meta, base_md, redacted = loaded
        if str((meta.get("governance") or {}).get("status") or "") == "deprecated":
            skipped.append({"doc_id": other_id, "reason": "deprecated"})
            continue

        anchors = list(entry["anchors"])
        if anchors:
            verified = [anchor for anchor in anchors if _anchor_in_text(anchor, base_md)]
            if not verified:
                skipped.append({"doc_id": other_id, "reason": "unverified_anchor"})
                continue
            anchors = verified

        ref_ext_hash = None
        ext_path = ddir / "extraction.md"
        if ext_path.is_file():
            ext_raw = ext_path.read_text(encoding="utf-8", errors="replace").strip()
            if ext_raw:
                ext_redacted, _cnt = redact_text(ext_raw)
                combined = f"{redacted.rstrip()}\n\n---\n\n{ext_redacted}\n"
                if used_bytes + len(combined.encode("utf-8")) <= budget_bytes:
                    redacted = combined
                    ref_ext_hash = ((meta.get("extraction") or {}).get("last_applied") or {}).get("output_hash")

        body_bytes = len(redacted.encode("utf-8"))
        if not redacted.strip() or used_bytes + body_bytes > budget_bytes:
            skipped.append({"doc_id": other_id, "reason": "budget"})
            continue

        used_bytes += body_bytes
        selected.append(
            SelectedReference(
                doc_id=other_id,
                priority=int(entry["priority"]),
                anchors=anchors,
                base_fingerprint=compute_base_fingerprint(
                    category=str(meta.get("category") or ""),
                    scenario=str(meta.get("scenario") or ""),
                    source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
                    base_md=base_md,
                ),
                content_hash=(meta.get("source") or {}).get("content_hash"),
                revision=int((meta.get("governance") or {}).get("revision", 1) or 1),
                body_bytes=body_bytes,
                redacted_body=redacted,
                reason=str(entry["reason"]),
                extraction_output_hash=str(ref_ext_hash) if ref_ext_hash else None,
            )
        )

    if not selected:
        return SelectionOutcome(
            status="no_match",
            considered=len(ordered),
            skipped=skipped,
            reason="no eligible reference",
        )
    return SelectionOutcome(status="selected", references=selected, considered=len(ordered), skipped=skipped)


def manifest_path(snapshot_dir: Path) -> Path:
    return snapshot_dir / "inputs" / _MANIFEST_NAME


def load_manifest(snapshot_dir: Path) -> dict[str, Any]:
    path = manifest_path(snapshot_dir)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_manifest_atomic(snapshot_dir: Path, manifest: dict[str, Any]) -> None:
    path = manifest_path(snapshot_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def reference_entries(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in (manifest.get("inputs") or []) if str(item.get("role") or "") == "reference"]


def prepare_job_references(
    root: Path,
    *,
    job: dict[str, Any],
    lease_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Resolve and freeze reference evidence for a claimed job before the Agent starts.

    Explicit references were frozen at submission time; automatic selection happens here so
    documents committed while the job was queued are still considered. Files are written into
    an unpublished subdirectory first, then the manifest is atomically replaced.
    """
    sdir = Path(str(job["snapshot_dir"]))
    manifest = load_manifest(sdir)
    if not manifest:
        return {"mode": REFERENCE_MODE_LEGACY, "prepared": False, "reference_doc_ids": [], "reused": False}

    mode = str(manifest.get("reference_mode") or REFERENCE_MODE_LEGACY)
    frozen_ids = [str(entry.get("doc_id") or "") for entry in reference_entries(manifest)]

    if mode == REFERENCE_MODE_LEGACY:
        return {"mode": mode, "prepared": False, "reference_doc_ids": frozen_ids, "reused": True}

    if manifest.get("references_prepared"):
        return {
            "mode": mode,
            "prepared": True,
            "reference_doc_ids": frozen_ids,
            "reused": True,
            "selection": manifest.get("reference_selection"),
        }

    if mode == REFERENCE_MODE_EXPLICIT:
        manifest["references_prepared"] = True
        write_manifest_atomic(sdir, manifest)
        return {"mode": mode, "prepared": True, "reference_doc_ids": frozen_ids, "reused": False}

    outcome = select_reference_docs(root, doc_id=str(job["doc_id"]))
    pending_dir = sdir / PENDING_REFERENCE_DIR
    pending_dir.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    for ref in outcome.references:
        rel = f"{PENDING_REFERENCE_DIR}/{ref.input_id}.md"
        (sdir / rel).write_text(ref.redacted_body, encoding="utf-8")
        entries.append(ref.to_manifest_entry(rel))

    inputs = [item for item in (manifest.get("inputs") or []) if str(item.get("role") or "") != "reference"]
    inputs.extend(entries)
    manifest["inputs"] = inputs
    manifest["reference_mode"] = REFERENCE_MODE_AUTO
    manifest["reference_selection"] = outcome.to_event_payload()
    manifest["references_prepared"] = True

    if lease_check is not None and not lease_check():
        raise LeaseLostError("Worker lost lease before publishing the reference manifest.")

    write_manifest_atomic(sdir, manifest)
    return {
        "mode": REFERENCE_MODE_AUTO,
        "prepared": True,
        "reference_doc_ids": [ref.doc_id for ref in outcome.references],
        "reused": False,
        "selection": outcome.to_event_payload(),
    }


def candidate_citations(candidate: dict[str, Any]) -> list[str]:
    """Return the distinct snapshot input_ids cited by a validated candidate."""
    seen: list[str] = []
    for item in candidate.get("items") or []:
        if not isinstance(item, dict):
            continue
        for evidence in item.get("evidences") or []:
            if not isinstance(evidence, dict):
                continue
            input_id = str(evidence.get("input_id") or "").strip()
            if input_id and input_id not in seen:
                seen.append(input_id)
    return seen


def cited_references(
    root: Path,
    snapshot_dir: Path,
    candidate: dict[str, Any],
) -> list[dict[str, Any]]:
    """Map candidate citations back to the frozen reference entries, deduplicated by doc_id."""
    manifest = load_manifest(snapshot_dir)
    by_input = {
        str(entry.get("input_id") or ""): entry
        for entry in reference_entries(manifest)
        if entry.get("input_id")
    }
    cited: list[dict[str, Any]] = []
    seen: set[str] = set()
    for input_id in candidate_citations(candidate):
        entry = by_input.get(input_id)
        if entry is None:
            continue
        doc_id = str(entry.get("doc_id") or "")
        if not doc_id or doc_id in seen:
            continue
        seen.add(doc_id)
        fingerprint = str(entry.get("base_fingerprint") or "")
        if not fingerprint:
            # Legacy snapshot: adopt the current committed fingerprint instead of failing.
            _meta, current, _reason = _current_reference_fingerprint(root, doc_id)
            fingerprint = current or ""
        dependency = {"doc_id": doc_id, "base_fingerprint": fingerprint}
        if "extraction_output_hash" in entry:
            dependency["extraction_output_hash"] = entry["extraction_output_hash"]
        cited.append(dependency)
    cited.sort(key=lambda item: item["doc_id"])
    return cited


def _current_reference_fingerprint(root: Path, doc_id: str) -> tuple[dict[str, Any] | None, str | None, str]:
    """Return (meta, fingerprint, reason) for a committed reference document."""
    ddir = find_doc_dir(root, doc_id)
    if ddir is None:
        return None, None, "missing"
    loaded = _read_committed_body(ddir)
    if loaded is None:
        return None, None, "missing"
    meta, base_md, _redacted = loaded
    if str((meta.get("governance") or {}).get("status") or "") == "deprecated":
        return meta, None, "deprecated"
    fingerprint = compute_base_fingerprint(
        category=str(meta.get("category") or ""),
        scenario=str(meta.get("scenario") or ""),
        source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
        base_md=base_md,
    )
    return meta, fingerprint, "available"


def reference_dependency_problems(root: Path, references: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Report references that are missing, deprecated, or whose base fingerprint changed."""
    problems: list[dict[str, Any]] = []
    for reference in references or []:
        if not isinstance(reference, dict):
            continue
        doc_id = str(reference.get("doc_id") or "")
        if not doc_id:
            continue
        _meta, current, reason = _current_reference_fingerprint(root, doc_id)
        if reason != "available":
            problems.append({"doc_id": doc_id, "reason": reason})
            continue
        expected = str(reference.get("base_fingerprint") or "")
        if expected and current and expected != current:
            problems.append(
                {
                    "doc_id": doc_id,
                    "reason": "fingerprint_mismatch",
                    "expected": expected,
                    "current": current,
                }
            )
    return problems
