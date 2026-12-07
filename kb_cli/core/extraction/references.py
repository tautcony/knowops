"""Reference evidence selection, freezing, provenance, and version checks for extraction jobs."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from kb_cli.core.doc_utils import find_doc_dir
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.extraction.state import compute_base_fingerprint
from kb_cli.core.redact import redact_text
from kb_cli.core.search.knowledge_graph import (
    edge_reviews_warning,
    graph_projection_is_pending,
    read_edge_reviews,
)

REFERENCE_MODE_AUTO = "auto"
REFERENCE_MODE_EXPLICIT = "explicit"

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
            "file": file_rel,
            "base_fingerprint": self.base_fingerprint,
            "selection": {"priority": self.priority, "anchors": self.anchors, "reason": self.reason},
        }


def _anchor_in_text(anchor: str, text: str) -> bool:
    needle = anchor.strip().lower()
    return bool(needle) and needle in text.lower()


def _open_index(root: Path) -> Any | None:
    from kb_cli.core.config import resolve_index_db_url
    from kb_cli.core.db import index_db_file, is_sqlite_url, open_index_db

    if is_sqlite_url(resolve_index_db_url(root)) and not index_db_file(root).is_file():
        return None
    try:
        session, _generation = open_index_db(root, read_only=True)
    except Exception:
        return None
    return session


def _read_committed_body(ddir: Path) -> tuple[dict[str, Any], str, str] | None:
    meta_path = ddir / "doc.meta.json"
    md_path = ddir / "doc.md"
    if not meta_path.is_file() or not md_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        base_md = md_path.read_text(encoding="utf-8")
    except Exception:
        return None
    redacted, _count = redact_text(base_md)
    return meta, base_md, redacted


def _collect_raw_evidence(session: Any, doc_id: str) -> list[tuple[str, int, str, str]]:
    """Collect unverified candidate evidence tuples (other_doc_id, priority, anchor, reason)."""
    from sqlalchemy import case, func, literal, or_, select
    from sqlalchemy.orm import aliased
    from kb_cli.core.models.index import CodeSymbol, DocEntity, GraphEdge, GraphEvidence

    evidence: list[tuple[str, int, str, str]] = []
    doc_node = f"doc:{doc_id}"

    # Tiers 1, 3, and 4 from active doc-to-doc graph_edges.
    other_doc_expr = case(
        (GraphEdge.source_node_id == doc_node, func.substr(GraphEdge.target_node_id, 5)),
        else_=func.substr(GraphEdge.source_node_id, 5),
    )
    for row in session.execute(
        select(
            GraphEdge.edge_id,
            other_doc_expr.label("other_doc_id"),
            GraphEdge.origins_json,
        ).where(
            GraphEdge.effective_state == "active",
            GraphEdge.source_node_id.like("doc:%"),
            GraphEdge.target_node_id.like("doc:%"),
            or_(GraphEdge.source_node_id == doc_node, GraphEdge.target_node_id == doc_node),
        )
    ).mappings().all():
        other_id = str(row["other_doc_id"] or "")
        if not other_id or other_id == doc_id:
            continue
        try:
            origins = set(json.loads(row["origins_json"] or "[]"))
        except Exception:
            origins = set()
        if "metadata" in origins or "markdown" in origins:
            evidence.append((other_id, 1, "", "metadata/markdown relation"))
        if "extraction" in origins:
            evidence.append((other_id, 3, "", "extraction relation"))
        if "inferred" in origins:
            # Shared-entity inferred edges are verified with anchors and mentions below.
            ev_rows = session.execute(
                select(GraphEvidence.evidence_json).where(
                    GraphEvidence.edge_id == str(row["edge_id"]),
                    GraphEvidence.origin == "inferred",
                )
            ).scalars().all()
            non_shared = False
            for ev_json in ev_rows:
                try:
                    note = (json.loads(ev_json or "{}") or {}).get("note")
                except Exception:
                    note = None
                if not str(note or "").startswith("共享实体:"):
                    non_shared = True
                    break
            if not ev_rows or non_shared:
                evidence.append((other_id, 4, "", "inferred relation"))

    # Tier 2: active resolved CodeGraph edges between declared symbols of doc_id and other_doc_id.
    ce = aliased(GraphEdge)
    d1 = aliased(GraphEdge)
    d2 = aliased(GraphEdge)
    s1 = aliased(CodeSymbol)
    s2 = aliased(CodeSymbol)
    tier2_other = case(
        (d1.source_node_id == doc_node, func.substr(d2.source_node_id, 5)),
        else_=func.substr(d1.source_node_id, 5),
    )
    for row in session.execute(
        select(
            tier2_other.label("other_doc_id"),
            GraphEvidence.locator_json,
            s2.name.label("s2_name"),
            s1.name.label("s1_name"),
        )
        .distinct()
        .select_from(ce)
        .join(
            d1,
            (d1.target_node_id == ce.source_node_id)
            & (d1.predicate == "declares")
            & (d1.effective_state == "active")
            & d1.source_node_id.like("doc:%"),
        )
        .join(
            d2,
            (d2.target_node_id == ce.target_node_id)
            & (d2.predicate == "declares")
            & (d2.effective_state == "active")
            & d2.source_node_id.like("doc:%"),
        )
        .outerjoin(
            GraphEvidence,
            (GraphEvidence.edge_id == ce.edge_id) & (GraphEvidence.origin == "codegraph"),
        )
        .outerjoin(s1, func.concat(literal("sym:"), s1.symbol_id) == ce.source_node_id)
        .outerjoin(s2, func.concat(literal("sym:"), s2.symbol_id) == ce.target_node_id)
        .where(
            ce.effective_state == "active",
            ce.resolution_state == "resolved",
            ce.source_node_id.like("sym:%"),
            ce.target_node_id.like("sym:%"),
            or_(d1.source_node_id == doc_node, d2.source_node_id == doc_node),
            d1.source_node_id != d2.source_node_id,
        )
    ).mappings().all():
        other_id = str(row["other_doc_id"] or "")
        if not other_id or other_id == doc_id:
            continue
        target_name = None
        if row["locator_json"]:
            try:
                target_name = (json.loads(row["locator_json"]) or {}).get("target_name")
            except Exception:
                target_name = None
        anchor = str(target_name or row["s2_name"] or row["s1_name"] or "")
        evidence.append((other_id, 2, anchor, "codegraph edge"))

    # Tier 4: shared exact entities (length >= MIN_ANCHOR_LEN) with valid mentions edges on both ends.
    mentions_states: dict[tuple[str, str], str] = {}
    for row in session.execute(
        select(
            GraphEdge.source_node_id,
            GraphEdge.target_node_id,
            GraphEdge.effective_state,
        ).where(
            GraphEdge.predicate == "mentions",
            GraphEdge.source_node_id.like("doc:%"),
            GraphEdge.target_node_id.like("entity:%"),
        )
    ).mappings().all():
        src_doc = str(row["source_node_id"])[4:]
        # target_node_id format: entity:<kind>:<source_id>:<entity>
        parts = str(row["target_node_id"]).split(":", 3)
        if len(parts) == 4:
            mentions_states[(src_doc, parts[3].lower())] = str(row["effective_state"])

    e1 = aliased(DocEntity)
    e2 = aliased(DocEntity)
    for row in session.execute(
        select(
            e2.doc_id.label("other_doc_id"),
            e1.entity.label("anchor"),
            e1.entity_lower.label("anchor_lower"),
        )
        .select_from(e1)
        .join(e2, (e1.entity_lower == e2.entity_lower) & (e1.doc_id != e2.doc_id))
        .where(e1.doc_id == doc_id, func.length(e1.entity) >= MIN_ANCHOR_LEN)
    ).mappings().all():
        other_id = str(row["other_doc_id"] or "")
        anchor = str(row["anchor"] or "")
        anchor_lower = str(row["anchor_lower"] or "").lower()
        if not other_id or other_id == doc_id:
            continue
        src_state = mentions_states.get((doc_id, anchor_lower))
        dst_state = mentions_states.get((other_id, anchor_lower))
        if src_state is not None and src_state != "active":
            continue
        if dst_state is not None and dst_state != "active":
            continue
        evidence.append((other_id, 4, anchor, "shared entity"))

    return evidence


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
        if graph_projection_is_pending(conn):
            return SelectionOutcome(status="index_unavailable", reason="graph projection is pending")
        _reviews, reviews_warn = read_edge_reviews(root)
        if reviews_warn or edge_reviews_warning(conn):
            return SelectionOutcome(status="index_unavailable", reason="edge reviews corrupt")

        from sqlalchemy import select
        from kb_cli.core.models.index import DocsMeta

        doc_rows = {
            str(row["doc_id"]): dict(row)
            for row in conn.execute(select(DocsMeta.doc_id, DocsMeta.status)).mappings().all()
        }
        if doc_id not in doc_rows:
            return SelectionOutcome(status="no_match", reason="document is not indexed")
        raw_evidence = _collect_raw_evidence(conn, doc_id)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    by_target: dict[str, list[tuple[int, str, str]]] = {}
    for other_id, priority, anchor, reason in raw_evidence:
        by_target.setdefault(other_id, []).append((priority, anchor, reason))

    skipped: list[dict[str, Any]] = []
    verified_targets: list[dict[str, Any]] = []

    for other_id in sorted(by_target):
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

        # Verify each evidence item before deduplicating by target.
        verified_items: list[tuple[int, str, str]] = []
        for priority, anchor, reason in by_target[other_id]:
            if anchor and not _anchor_in_text(anchor, base_md):
                continue
            verified_items.append((priority, anchor, reason))

        if not verified_items:
            skipped.append({"doc_id": other_id, "reason": "unverified_anchor"})
            continue

        best_priority = min(item[0] for item in verified_items)
        best_reason = next(item[2] for item in verified_items if item[0] == best_priority)
        distinct_anchors_at_best = sorted({item[1] for item in verified_items if item[0] == best_priority and item[1]})
        all_verified_anchors = sorted({item[1] for item in verified_items if item[1]})

        verified_targets.append(
            {
                "doc_id": other_id,
                "priority": best_priority,
                "distinct_best_anchors": len(distinct_anchors_at_best),
                "anchors": all_verified_anchors,
                "reason": best_reason,
                "meta": meta,
                "base_md": base_md,
                "redacted": redacted,
            }
        )

    ordered = sorted(
        verified_targets,
        key=lambda item: (item["priority"], -item["distinct_best_anchors"], item["doc_id"]),
    )

    selected: list[SelectedReference] = []
    used_bytes = 0

    for item in ordered:
        other_id = item["doc_id"]
        if len(selected) >= limit:
            skipped.append({"doc_id": other_id, "reason": "limit"})
            continue

        redacted = item["redacted"]
        body_bytes = len(redacted.encode("utf-8"))
        if not redacted.strip() or used_bytes + body_bytes > budget_bytes:
            skipped.append({"doc_id": other_id, "reason": "budget"})
            continue

        meta = item["meta"]
        base_md = item["base_md"]
        used_bytes += body_bytes
        selected.append(
            SelectedReference(
                doc_id=other_id,
                priority=int(item["priority"]),
                anchors=list(item["anchors"]),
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
                reason=str(item["reason"]),
            )
        )

    considered = len(by_target)
    if not selected:
        return SelectionOutcome(
            status="no_match",
            considered=considered,
            skipped=skipped,
            reason="no eligible reference",
        )
    return SelectionOutcome(status="selected", references=selected, considered=considered, skipped=skipped)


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
        raise KBError(
            code="INVALID_SNAPSHOT_MANIFEST",
            message=f"Missing or unreadable manifest.json in snapshot '{sdir}'.",
            exit_code=EXIT_ERROR,
        )

    mode = str(manifest.get("reference_mode") or "")
    if mode not in (REFERENCE_MODE_AUTO, REFERENCE_MODE_EXPLICIT):
        raise KBError(
            code="INVALID_SNAPSHOT_MANIFEST",
            message=f"Snapshot manifest '{sdir}' has invalid or missing reference_mode '{mode}'.",
            exit_code=EXIT_ERROR,
        )

    frozen_ids = [str(entry.get("doc_id") or "") for entry in reference_entries(manifest)]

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
            raise KBError(
                code="MISSING_REFERENCE_FINGERPRINT",
                message=f"Snapshot reference entry for '{doc_id}' is missing base_fingerprint.",
                exit_code=EXIT_ERROR,
            )
        cited.append({"doc_id": doc_id, "base_fingerprint": fingerprint})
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
        if not expected or (current and expected != current):
            problems.append(
                {
                    "doc_id": doc_id,
                    "reason": "fingerprint_mismatch" if expected else "missing_fingerprint",
                    "expected": expected,
                    "current": current,
                }
            )
    return problems
