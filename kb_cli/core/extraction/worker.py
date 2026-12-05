"""Extraction worker and controlled publish/merge execution."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.extraction.agent_adapter import AgentExecutionError, extract_text_from_content, run_agent
from kb_cli.core.extraction.queue import (
    allocate_stable_group_id_from_groups,
    allocate_stable_ids_local,
    allocate_stable_worker_id_from_workers,
    claim_next_job,
    claim_next_sync_chunk,
    finish_job_status,
    finish_sync_chunk,
    get_job_status,
    local_host_slug,
    record_job_event,
    renew_lease,
    requeue_or_fail_job,
    update_job_phase,
    update_job_usage,
    upsert_job_event,
    upsert_worker_heartbeat,
)
from kb_cli.core.extraction.state import (
    compute_base_fingerprint,
    compute_extraction_output_hash,
    strip_extraction_section,
)
from kb_cli.core.extraction.tagging import apply_suggested_tags
from kb_cli.core.extraction.references import (
    LeaseLostError,
    cited_references,
    prepare_job_references,
    reference_dependency_problems,
)
from kb_cli.core.extraction.validator import (
    VALID_RELATION_TYPES,
    assert_valid_candidate,
    load_snapshot_inputs,
    render_extraction_section,
)
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.search.index import run_index
from kb_cli.core.config import load_taxonomy
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.meta import extract_sections


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _apply_suggested_relations(
    root: Path,
    doc_id: str,
    meta: dict[str, Any],
    candidate: dict[str, Any],
) -> int:
    """Materialize LLM-suggested document relations into `meta['relations']` with `status='draft'`."""
    suggestions = candidate.get("suggested_relations")
    if not isinstance(suggestions, list) or not suggestions:
        return 0
    existing_rels = list(meta.get("relations") or [])
    existing_pairs = {
        (str(r.get("type") or ""), str(r.get("target_doc_id") or ""))
        for r in existing_rels
        if r.get("target_doc_id")
    }
    existing_targets = {str(r.get("target_doc_id") or "") for r in existing_rels if r.get("target_doc_id")}
    added = 0
    for entry in suggestions:
        if not isinstance(entry, dict):
            continue
        rel_type = str(entry.get("type") or "").strip()
        target_id = str(entry.get("target_doc_id") or "").strip()
        if not target_id or target_id == doc_id or rel_type not in VALID_RELATION_TYPES:
            continue
        if (rel_type, target_id) in existing_pairs or target_id in existing_targets:
            continue
        if not find_doc_dir(root, target_id):
            continue
        rel: dict[str, Any] = {
            "type": rel_type,
            "target_doc_id": target_id,
            "status": "draft",
        }
        note = str(entry.get("note") or "").strip()
        if note:
            rel["note"] = note
        existing_rels.append(rel)
        existing_pairs.add((rel_type, target_id))
        existing_targets.add(target_id)
        added += 1
    if added:
        meta["relations"] = existing_rels
    return added


def apply_validated_candidate(
    root: Path,
    *,
    doc_id: str,
    job: dict[str, Any],
    candidate: dict[str, Any],
    expected_revision: int | None = None,
    respect_lock: bool = True,
) -> dict[str, Any]:
    """Verify base_fingerprint & lock status under workspace_lock, then render and commit doc.md + meta + index."""
    ddir = find_doc_dir(root, doc_id)
    if not ddir or not (ddir / "doc.meta.json").is_file() or not (ddir / "doc.md").is_file():
        finish_job_status(
            root,
            job_id=job["job_id"],
            status="superseded",
            error_code="DOC_NOT_FOUND",
            error_message=f"Document '{doc_id}' no longer exists.",
        )
        return {"status": "superseded", "reason": "doc_not_found"}

    meta_path = ddir / "doc.meta.json"
    md_path = ddir / "doc.md"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    cur_md = md_path.read_text(encoding="utf-8")
    base_md, _ = strip_extraction_section(cur_md)

    cur_rev = int((meta.get("governance") or {}).get("revision", 1))
    if expected_revision is not None and cur_rev != expected_revision:
        raise KBError(
            code="REVISION_MISMATCH",
            message=f"Expected revision {expected_revision}, but current revision is {cur_rev}.",
            exit_code=EXIT_MERGE_CONFLICT,
            details={"doc_id": doc_id, "current_revision": cur_rev},
        )

    cur_fp = compute_base_fingerprint(
        category=str(meta.get("category") or ""),
        scenario=str(meta.get("scenario") or ""),
        source_content_hash=str((meta.get("source") or {}).get("content_hash") or ""),
        base_md=base_md,
    )
    if cur_fp != job["base_fingerprint"]:
        finish_job_status(
            root,
            job_id=job["job_id"],
            status="superseded",
            error_code="VERSION_CONFLICT",
            error_message="Base document changed while extraction job was in flight.",
        )
        record_job_event(
            root,
            job["job_id"],
            phase="publish",
            event_type="superseded",
            message="Base document fingerprint changed; marked superseded.",
        )
        return {"status": "superseded", "reason": "base_fingerprint_mismatch"}

    has_upstream_proposed = (ddir / "doc.md.proposed").is_file() or (ddir / "doc.meta.proposed.json").is_file()
    is_locked = bool((meta.get("governance") or {}).get("lock_human_edits"))

    cited = cited_references(root, Path(str(job["snapshot_dir"])), candidate)
    reference_problems = reference_dependency_problems(root, cited)
    if reference_problems:
        affected = sorted({str(item["doc_id"]) for item in reference_problems})
        finish_job_status(
            root,
            job_id=job["job_id"],
            status="superseded",
            error_code="REFERENCE_VERSION_CONFLICT",
            error_message=f"Cited reference document(s) changed or unavailable: {', '.join(affected)}.",
        )
        record_job_event(
            root,
            job["job_id"],
            phase="publish",
            event_type="superseded",
            message=f"Cited reference version changed; marked superseded ({', '.join(affected)}).",
            payload={"references": reference_problems},
        )
        return {"status": "superseded", "reason": "reference_version_mismatch", "references": affected}

    if respect_lock and (is_locked or has_upstream_proposed):
        sdir = Path(job["snapshot_dir"])
        (sdir / "candidate.validated.json").write_text(
            json.dumps(candidate, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        finish_job_status(root, job_id=job["job_id"], status="pending_merge", phase="publish")
        record_job_event(
            root,
            job["job_id"],
            phase="publish",
            event_type="pending_merge",
            message="Document is human-locked or has pending .proposed; awaiting kb-cli merge --job.",
        )
        return {"status": "pending_merge", "doc_id": doc_id, "job_id": job["job_id"]}

    if has_upstream_proposed:
        raise KBError(
            code="UPSTREAM_PROPOSED_PENDING",
            message=f"Document '{doc_id}' has unresolved .proposed changes; resolve them before merging extraction job.",
            exit_code=EXIT_MERGE_CONFLICT,
        )

    enh_block = render_extraction_section(
        candidate,
        job_id=job["job_id"],
        profile_id=job["profile_id"],
        profile_version=job["profile_version"],
        doc_id=doc_id,
        base_fingerprint=cur_fp,
    )
    extraction_md = f"{enh_block.rstrip()}\n"
    out_hash = compute_extraction_output_hash(extraction_md)

    profile_json_path = Path(job["snapshot_dir"]) / "profile.json"
    agent_name = "pi"
    if profile_json_path.is_file():
        agent_name = str(json.loads(profile_json_path.read_text(encoding="utf-8")).get("agent") or "pi")

    applied_at = utc_now_iso()
    extraction_json_payload = {
        "schema_version": str(candidate.get("schema_version") or "1.0"),
        "doc_id": doc_id,
        "job_id": job["job_id"],
        "profile_id": job["profile_id"],
        "profile_version": job["profile_version"],
        "agent": agent_name,
        "base_fingerprint": cur_fp,
        "base_revision": cur_rev + 1,
        "applied_at": applied_at,
        "items": candidate.get("items") or [],
    }

    meta["sections"] = extract_sections(base_md)
    meta["governance"]["revision"] = cur_rev + 1
    if meta["governance"].get("status") == "published":
        meta["governance"]["update_state"] = "needs_review"

    apply_suggested_tags(meta, candidate, load_taxonomy(root))
    _apply_suggested_relations(root, doc_id, meta, candidate)

    prev_last = (meta.get("extraction") or {}).get("last_applied")
    prev_fp = prev_last.get("base_fingerprint") if isinstance(prev_last, dict) else None
    cascade_depth = 1 if prev_fp and prev_fp == cur_fp else 0

    meta.setdefault("extraction", {})["last_applied"] = {
        "job_id": job["job_id"],
        "profile_id": job["profile_id"],
        "profile": job["profile_id"],
        "profile_version": job["profile_version"],
        "agent": agent_name,
        "base_fingerprint": cur_fp,
        "base_content_hash": (meta.get("source") or {}).get("content_hash"),
        "base_revision": cur_rev + 1,
        "output_hash": out_hash,
        "cascade_depth": cascade_depth,
        "applied_at": applied_at,
    }
    meta["extraction"]["last_applied"]["references"] = cited

    _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))
    if base_md != cur_md:
        _atomic_write_text(md_path, base_md)
    _atomic_write_text(ddir / "extraction.md", extraction_md)
    _atomic_write_text(ddir / "extraction.json", json.dumps(extraction_json_payload, ensure_ascii=False, indent=2))
    run_index(root, doc_id=doc_id, rebuild=False)

    finish_job_status(root, job_id=job["job_id"], status="succeeded", phase="done")
    record_job_event(
        root,
        job["job_id"],
        phase="done",
        event_type="succeeded",
        message=f"Applied extraction to {doc_id} (revision={cur_rev + 1}).",
    )
    return {"status": "succeeded", "doc_id": doc_id, "job_id": job["job_id"], "revision": cur_rev + 1}


def process_one_job(
    root: Path,
    *,
    worker_id: str,
    lease_sec: int = 120,
    pi_bin: str | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    """Claim and execute a single queued extraction job."""
    upsert_worker_heartbeat(root, worker_id, status="active")
    job = claim_next_job(root, worker_id=worker_id, lease_sec=lease_sec)
    if job is None:
        upsert_worker_heartbeat(root, worker_id, status="idle")
        return None

    job_id = job["job_id"]
    upsert_worker_heartbeat(root, worker_id, status="active", active_job_id=job_id)
    if log_fn is not None:
        log_fn(f"[{worker_id}] Claimed job {job_id} (doc={job['doc_id']}, profile={job['profile_id']}, attempt={job['attempt']}/{job['max_attempts']})")
    lease_token = job["lease_token"]
    sdir = Path(job["snapshot_dir"]).resolve()

    try:
        profile_meta = json.loads((sdir / "profile.json").read_text(encoding="utf-8"))
        skill_files = [sdir / ".agents" / "skills" / sid / "SKILL.md" for sid in (profile_meta.get("skills") or [])]

        try:
            ref_prep = prepare_job_references(
                root,
                job=job,
                lease_check=lambda: renew_lease(
                    root, job_id=job_id, lease_token=lease_token, lease_sec=lease_sec
                ),
            )
        except LeaseLostError as exc:
            raise AgentExecutionError("LEASE_LOST", str(exc), transient=True)

        ref_payload: dict[str, Any] = {
            "mode": ref_prep["mode"],
            "prepared": bool(ref_prep["prepared"]),
            "reused": bool(ref_prep.get("reused")),
            "reference_doc_ids": ref_prep["reference_doc_ids"],
        }
        if ref_prep.get("selection"):
            ref_payload["selection"] = ref_prep["selection"]
        ref_count = len(ref_prep["reference_doc_ids"])
        if ref_prep["mode"] == "legacy":
            ref_message = "Snapshot predates reference tracking; keeping its existing inputs."
        elif ref_prep.get("reused"):
            ref_message = f"Reused {ref_count} frozen reference(s)."
        else:
            ref_message = f"Froze {ref_count} reference(s) ({ref_prep['mode']})."
        record_job_event(
            root,
            job_id,
            phase="prepare",
            event_type="references_prepared",
            message=ref_message,
            payload=ref_payload,
        )

        agent_name = str(profile_meta.get("agent") or "acp")
        update_job_phase(root, job_id=job_id, lease_token=lease_token, phase="agent_exec")
        record_job_event(root, job_id, phase="agent_exec", event_type="started", message=f"Starting {agent_name} agent.")

        def _normalize_usage(raw_u: Any) -> dict[str, Any] | None:
            if not isinstance(raw_u, dict) or not raw_u:
                return None
            inp = int(raw_u.get("input") or raw_u.get("inputTokens") or raw_u.get("input_tokens") or raw_u.get("prompt_tokens") or 0)
            out = int(raw_u.get("output") or raw_u.get("outputTokens") or raw_u.get("output_tokens") or raw_u.get("completion_tokens") or 0)
            cr = int(raw_u.get("cacheRead") or raw_u.get("cachedReadTokens") or raw_u.get("cache_read_tokens") or 0)
            cw = int(raw_u.get("cacheWrite") or raw_u.get("cachedWriteTokens") or raw_u.get("cache_write_tokens") or 0)
            tot = int(raw_u.get("totalTokens") or raw_u.get("total_tokens") or (inp + out + cr + cw))
            cost_val = raw_u.get("cost")
            cost_num = 0.0
            if isinstance(cost_val, dict):
                cost_num = float(cost_val.get("total") or cost_val.get("amount") or 0.0)
            elif isinstance(cost_val, (int, float)):
                cost_num = float(cost_val)
            if tot == 0 and inp == 0 and out == 0:
                return None
            return {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_tokens": cr,
                "cache_write_tokens": cw,
                "total_tokens": tot,
                "cost": round(cost_num, 6) if cost_num else 0.0,
            }

        def _extract_model_name(obj: Any) -> str | None:
            if not isinstance(obj, dict):
                return None
            m = obj.get("model")
            p = obj.get("provider")
            if isinstance(m, str) and m.strip():
                m_str = m.strip()
                if isinstance(p, str) and p.strip() and "/" not in m_str:
                    return f"{p.strip()}/{m_str}"
                return m_str
            return None

        usage_totals: dict[str, Any] = {
            "model": None,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "total_tokens": 0,
            "cost": 0.0,
            "has_usage": False,
        }

        def _record_usage(raw_u: Any, model_name: str | None = None) -> None:
            if model_name and not usage_totals["model"]:
                usage_totals["model"] = model_name
            elif model_name:
                usage_totals["model"] = model_name
            norm = _normalize_usage(raw_u)
            if not norm:
                return
            usage_totals["has_usage"] = True
            if norm["input_tokens"] == 0 and norm["output_tokens"] == 0:
                # Context-occupancy-only usage_update (pi-acp / dsh-acp `used` tokens)
                usage_totals["total_tokens"] = max(int(usage_totals["total_tokens"]), norm["total_tokens"])
            else:
                usage_totals["input_tokens"] += norm["input_tokens"]
                usage_totals["output_tokens"] += norm["output_tokens"]
                usage_totals["cache_read_tokens"] += norm["cache_read_tokens"]
                usage_totals["cache_write_tokens"] += norm["cache_write_tokens"]
                usage_totals["total_tokens"] += norm["total_tokens"]
            usage_totals["cost"] = round(float(usage_totals["cost"]) + float(norm["cost"]), 6)

        turn_state: dict[str, Any] = {
            "turn": 1,
            "event_id": None,
            "text_chunks": [],
            "thinking_chars": 0,
            "usage": None,
            "usage_recorded": False,
            "last_flush": 0.0,
            "tool_calls": {},
        }

        def _flush_turn(force: bool = False) -> None:
            now_t = time.monotonic()
            if not force and (now_t - float(turn_state["last_flush"])) < 0.25:
                return
            text_body = "".join(turn_state["text_chunks"]).strip()
            thinking_chars = int(turn_state["thinking_chars"])
            if not text_body and thinking_chars > 0:
                msg = f"**[Turn {turn_state['turn']}]** _Thinking ({thinking_chars} chars)..._"
            elif text_body:
                msg = f"**[Turn {turn_state['turn']}]**\n\n{text_body[:2000]}"
            else:
                return
            meta_payload: dict[str, Any] = {
                "turn": turn_state["turn"],
                "thinking_chars": thinking_chars,
                "text_chars": len(text_body),
            }
            if turn_state.get("usage"):
                meta_payload["usage"] = turn_state["usage"]
            turn_state["event_id"] = upsert_job_event(
                root,
                job_id,
                phase="agent_exec",
                event_type="message_update",
                message=msg,
                payload=meta_payload,
                event_id=turn_state["event_id"],
            )
            turn_state["last_flush"] = now_t

        def _on_ev(ev: dict[str, Any]) -> None:
            renew_lease(root, job_id=job_id, lease_token=lease_token, lease_sec=lease_sec)
            upsert_worker_heartbeat(root, worker_id, status="active", active_job_id=job_id)
            ev_type = str(ev.get("type") or "event")

            if ev_type == "turn_start":
                _flush_turn(force=True)
                turn_state["turn"] = int(turn_state["turn"]) + 1
                turn_state["event_id"] = None
                turn_state["text_chunks"] = []
                turn_state["thinking_chars"] = 0
                return

            if ev_type == "usage_update":
                ev_model = _extract_model_name(ev)
                if ev_model:
                    usage_totals["model"] = ev_model
                if isinstance(ev.get("usage"), dict):
                    turn_state["usage"] = ev["usage"]
                return

            if ev_type == "message_update":
                ev_model = _extract_model_name(ev) or _extract_model_name(ev.get("message"))
                if ev_model:
                    usage_totals["model"] = ev_model
                raw_u = ev.get("usage") or (ev.get("message") or {}).get("usage")
                if isinstance(raw_u, dict):
                    turn_state["usage"] = raw_u
                ame = ev.get("assistantMessageEvent") or {}
                ame_type = str(ame.get("type") or "")
                if ame_type == "text_delta":
                    delta = str(ame.get("delta") or "")
                    if delta:
                        turn_state["text_chunks"].append(delta)
                        _flush_turn(force=False)
                elif ame_type == "thinking_delta":
                    turn_state["thinking_chars"] = int(turn_state["thinking_chars"]) + len(str(ame.get("delta") or ""))
                    if turn_state["event_id"] is None:
                        _flush_turn(force=True)
                elif ame_type in ("text_end", "thinking_end"):
                    _flush_turn(force=True)
                return

            if ev_type == "message_end":
                msg_obj = ev.get("message") or {}
                ev_model = _extract_model_name(ev) or _extract_model_name(msg_obj)
                if isinstance(msg_obj, dict):
                    final_txt = extract_text_from_content(msg_obj.get("content")).strip()
                    if final_txt:
                        turn_state["text_chunks"] = [final_txt]
                    if isinstance(msg_obj.get("usage"), dict):
                        turn_state["usage"] = msg_obj["usage"]
                if isinstance(ev.get("usage"), dict) and not turn_state.get("usage"):
                    turn_state["usage"] = ev["usage"]
                if not turn_state.get("usage_recorded") and (turn_state.get("usage") or ev_model):
                    _record_usage(turn_state.get("usage"), ev_model)
                    if turn_state.get("usage"):
                        turn_state["usage_recorded"] = True
                _flush_turn(force=True)
                turn_state["event_id"] = None
                turn_state["text_chunks"] = []
                turn_state["thinking_chars"] = 0
                turn_state["usage"] = None
                turn_state["usage_recorded"] = False
                return

            if ev_type == "turn_end":
                ev_model = _extract_model_name(ev) or _extract_model_name(ev.get("message"))
                raw_u = ev.get("usage") or (ev.get("message") or {}).get("usage") or turn_state.get("usage")
                if not turn_state.get("usage_recorded") and (raw_u or ev_model):
                    _record_usage(raw_u, ev_model)
                _flush_turn(force=True)
                turn_state["event_id"] = None
                turn_state["text_chunks"] = []
                turn_state["thinking_chars"] = 0
                turn_state["usage"] = None
                turn_state["usage_recorded"] = False
                return

            if ev_type == "agent_end":
                _flush_turn(force=True)
                msgs = ev.get("messages") or []
                if not usage_totals["has_usage"] and isinstance(msgs, list):
                    for m in msgs:
                        if isinstance(m, dict) and m.get("role") == "assistant":
                            _record_usage(m.get("usage"), _extract_model_name(m))
                n_msgs = len(msgs)
                summary_parts = [f"{n_msgs} messages"]
                if usage_totals["model"]:
                    summary_parts.append(f"model: {usage_totals['model']}")
                if usage_totals["has_usage"]:
                    summary_parts.append(f"tokens: {usage_totals['total_tokens']}")
                record_job_event(
                    root,
                    job_id,
                    phase="agent_exec",
                    event_type="agent_end",
                    message=f"Agent finished ({', '.join(summary_parts)}).",
                    payload={
                        "model": usage_totals["model"],
                        "usage": {k: v for k, v in usage_totals.items() if k not in ("model", "has_usage")}
                        if usage_totals["has_usage"]
                        else None,
                    },
                )
                return

            if ev_type in ("tool_execution_start", "tool_execution_update", "tool_execution_end", "tool_call", "tool_call_update"):
                _flush_turn(force=True)
                tc_id = str(ev.get("toolCallId") or ev.get("tool_call_id") or "")
                t_calls: dict[str, dict[str, Any]] = turn_state["tool_calls"]
                entry = t_calls.setdefault(tc_id, {"event_id": None, "tool": "", "args": None, "status": "running", "result": ""})
                if ev.get("toolName") or ev.get("title"):
                    entry["tool"] = str(ev.get("toolName") or ev.get("title"))
                if ev.get("args") is not None:
                    entry["args"] = ev.get("args")
                if ev_type == "tool_execution_end":
                    entry["status"] = "error" if ev.get("isError") else "done"
                    res_obj = ev.get("result")
                    if isinstance(res_obj, dict):
                        entry["result"] = extract_text_from_content(res_obj.get("content")).strip()
                    elif isinstance(res_obj, str):
                        entry["result"] = res_obj.strip()
                elif ev_type == "tool_execution_update":
                    pres_obj = ev.get("partialResult")
                    if isinstance(pres_obj, dict):
                        ptxt = extract_text_from_content(pres_obj.get("content")).strip()
                        if ptxt:
                            entry["result"] = ptxt
                    elif isinstance(pres_obj, str) and pres_obj.strip():
                        entry["result"] = pres_obj.strip()
                elif ev_type == "tool_call_update":
                    if ev.get("status"):
                        entry["status"] = str(ev.get("status"))
                args_str = json.dumps(entry["args"], ensure_ascii=False) if entry["args"] is not None else "{}"
                lines_md = [f"**Tool `{entry['tool'] or 'unknown'}`** (`{entry['status']}`)", f"- Args: `{args_str[:300]}`"]
                if entry["result"]:
                    preview = entry["result"][:500].replace("```", "'''")
                    lines_md.append(f"- Result:\n```text\n{preview}\n```")
                entry["event_id"] = upsert_job_event(
                    root,
                    job_id,
                    phase="agent_exec",
                    event_type="tool_call",
                    message="\n".join(lines_md),
                    payload={
                        "tool_call_id": tc_id,
                        "tool_name": entry["tool"] or "unknown",
                        "status": entry["status"],
                        "args": entry["args"],
                        "result_preview": entry["result"][:1000] if entry["result"] else "",
                        "result_chars": len(entry["result"]),
                    },
                    event_id=entry["event_id"],
                )
                return

            if ev_type in ("message_start", "agent_start", "agent_settled"):
                return

            summary = str(ev.get("title") or ev.get("message") or json.dumps(ev, ensure_ascii=False))
            record_job_event(root, job_id, phase="agent_exec", event_type=ev_type, message=summary[:300])

        def _on_hb() -> None:
            renew_lease(root, job_id=job_id, lease_token=lease_token, lease_sec=lease_sec)
            upsert_worker_heartbeat(root, worker_id, status="active", active_job_id=job_id)

        inputs_map = load_snapshot_inputs(sdir)
        taxonomy = load_taxonomy(root)
        resolved_bin_override = pi_bin or (str(profile_meta.get("agent_bin") or "").strip() or None)
        configured_model = str(profile_meta.get("model") or "openai/gpt-4o-mini")
        configured_provider = str(profile_meta.get("provider") or "")
        agent_res = run_agent(
            snapshot_dir=sdir,
            cwd=root / "kb",
            model=configured_model,
            prompt=str(profile_meta.get("prompt") or ""),
            skill_files=skill_files,
            timeout_sec=int(profile_meta.get("timeout_sec") or 1800),
            agent_bin=resolved_bin_override,
            agent=agent_name,
            provider=configured_provider,
            thinking=str(profile_meta.get("thinking") or ""),
            system_prompt=str(profile_meta.get("system_prompt") or ""),
            tools=str(profile_meta.get("tools") or ""),
            validate_fn=lambda cand: assert_valid_candidate(cand, inputs_map, taxonomy),
            max_repair_turns=2,
            on_event=_on_ev,
            on_heartbeat=_on_hb,
            heartbeat_interval_sec=max(1.0, min(15.0, lease_sec / 3.0)),
        )

        final_model = usage_totals["model"] or (
            f"{configured_provider}/{configured_model}"
            if configured_provider and "/" not in configured_model
            else configured_model
        )
        final_usage = (
            {k: v for k, v in usage_totals.items() if k not in ("model", "has_usage")}
            if usage_totals["has_usage"]
            else None
        )
        update_job_usage(root, job_id=job_id, model=final_model, usage=final_usage)

        update_job_phase(root, job_id=job_id, lease_token=lease_token, phase="validate")
        assert_valid_candidate(agent_res.candidate, inputs_map, taxonomy)
        (sdir / "candidate.validated.json").write_text(
            json.dumps(agent_res.candidate, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        record_job_event(
            root,
            job_id,
            phase="validate",
            event_type="validated",
            message=f"Validated {len(agent_res.candidate.get('items') or [])} extracted item(s).",
            payload={"items_count": len(agent_res.candidate.get("items") or [])},
        )

        update_job_phase(root, job_id=job_id, lease_token=lease_token, phase="publish")
        if not renew_lease(root, job_id=job_id, lease_token=lease_token, lease_sec=lease_sec):
            raise AgentExecutionError("LEASE_LOST", "Worker lost lease before publish.", transient=True)

        # Acquire workspace lock ONLY for final version check & atomic commit
        with workspace_lock(root, exclusive=True):
            res = apply_validated_candidate(
                root,
                doc_id=job["doc_id"],
                job=job,
                candidate=agent_res.candidate,
                respect_lock=True,
            )
        return {"job_id": job_id, **res}

    except AgentExecutionError as exc:
        new_status = requeue_or_fail_job(
            root,
            job_id=job_id,
            lease_token=lease_token,
            error_code=exc.code,
            error_message=exc.message,
            transient=exc.transient,
        )
        return {"job_id": job_id, "status": new_status, "error_code": exc.code, "error": exc.message}
    except KBError as exc:
        new_status = requeue_or_fail_job(
            root,
            job_id=job_id,
            lease_token=lease_token,
            error_code=exc.code,
            error_message=exc.message,
            transient=False,
        )
        return {"job_id": job_id, "status": new_status, "error_code": exc.code, "error": exc.message}
    except Exception as exc:
        new_status = requeue_or_fail_job(
            root,
            job_id=job_id,
            lease_token=lease_token,
            error_code="WORKER_ERROR",
            error_message=str(exc),
            transient=False,
        )
        return {"job_id": job_id, "status": new_status, "error_code": "WORKER_ERROR", "error": str(exc)}


def process_one_sync_chunk(
    root: Path,
    *,
    worker_id: str,
    lease_sec: int = 300,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    """Claim and process one chunked source sync task if queued."""
    from kb_cli.core.pipeline.runner import process_sync_chunk

    chunk = claim_next_sync_chunk(root, worker_id=worker_id, lease_sec=max(60, lease_sec))
    if chunk is None:
        return None
    chunk_id = str(chunk["chunk_id"])
    lease_token = str(chunk["lease_token"])
    upsert_worker_heartbeat(root, worker_id, status="active", active_job_id=chunk_id)
    # Chunk execution is synchronous and can outlive the heartbeat staleness window;
    # refresh in the background so the cluster view and dispatcher keep seeing the worker.
    stop_beat = threading.Event()

    def _beat() -> None:
        while not stop_beat.wait(10.0):
            try:
                upsert_worker_heartbeat(root, worker_id, status="active", active_job_id=chunk_id)
            except Exception:
                return

    beat_thread = threading.Thread(target=_beat, name=f"kb-hb-{chunk_id}", daemon=True)
    beat_thread.start()
    if log_fn is not None:
        log_fn(
            f"[{worker_id}] Claimed sync chunk {chunk_id} "
            f"({chunk['chunk_index']}/{chunk['total_chunks']}, {len(chunk['source_keys'])} file(s))"
        )
    try:
        res = process_sync_chunk(
            root,
            source_id=chunk.get("source_id"),
            source_keys=chunk["source_keys"],
        )
        ing = res.get("ingest") or {}
        p_cnt = int(ing.get("processed") or 0)
        f_cnt = len(ing.get("failed") or [])
        finish_sync_chunk(
            root,
            chunk_id=chunk_id,
            lease_token=lease_token,
            ok=True,
            processed_count=p_cnt,
            failed_count=f_cnt,
            result=res,
        )
        return {"job_id": chunk_id, "status": "succeeded", "processed_count": p_cnt, "failed_count": f_cnt}
    except Exception as exc:
        finish_sync_chunk(
            root,
            chunk_id=chunk_id,
            lease_token=lease_token,
            ok=False,
            error_message=str(exc),
        )
        return {"job_id": chunk_id, "status": "failed", "error_code": "SYNC_CHUNK_ERROR", "error": str(exc)}
    finally:
        stop_beat.set()


def run_worker(
    root: Path,
    *,
    worker_id: str | None = None,
    group_id: str | None = None,
    once: bool = False,
    max_jobs: int | None = None,
    poll_interval: float = 1.0,
    lease_sec: int = 120,
    pi_bin: str | None = None,
    log_fn: Callable[[str], None] | None = None,
    heartbeat_interval_sec: float | None = None,
) -> dict[str, Any]:
    """Run extraction worker loop (or single pass when once=True)."""
    host_slug = local_host_slug()
    if worker_id:
        wid = worker_id
    else:
        _, wid = allocate_stable_ids_local(root, host=host_slug)
    started_at = utc_now_iso()
    processed: list[dict[str, Any]] = []
    succeeded_count = 0
    failed_count = 0

    def _meta() -> dict[str, Any]:
        return {
            "group_id": group_id or f"standalone-{host_slug}",
            "group_type": "tui" if group_id else "standalone",
            "host": host_slug,
            "ip": "127.0.0.1",
            "pid": os.getpid(),
            "started_at": started_at,
            "processed_count": len(processed),
            "succeeded_count": succeeded_count,
            "failed_count": failed_count,
        }

    upsert_worker_heartbeat(root, wid, status="idle", meta=_meta())
    last_heartbeat_at = time.monotonic()
    # Keep the worker visible to cluster/dispatch logic (45s staleness window) even while
    # it is blocked polling an empty queue or crunching a long sync chunk.
    heartbeat_interval = heartbeat_interval_sec or min(15.0, max(5.0, poll_interval))

    def _heartbeat(status: str = "idle", active_job_id: str | None = None) -> None:
        nonlocal last_heartbeat_at
        upsert_worker_heartbeat(root, wid, status=status, active_job_id=active_job_id, meta=_meta())
        last_heartbeat_at = time.monotonic()

    def _heartbeat_if_due() -> None:
        if time.monotonic() - last_heartbeat_at >= heartbeat_interval:
            _heartbeat("idle")

    def _idle_wait(seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, heartbeat_interval))
            _heartbeat_if_due()

    if log_fn is not None:
        log_fn(f"[{wid}] Started (workspace={root}, poll_interval={poll_interval}s, lease_sec={lease_sec}s)")

    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _on_sigterm(_signum: int, _frame: Any) -> None:
            raise KeyboardInterrupt
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        while True:
            sync_res = process_one_sync_chunk(root, worker_id=wid, lease_sec=lease_sec, log_fn=log_fn)
            if sync_res is not None:
                processed.append(sync_res)
                if sync_res.get("status") == "succeeded":
                    succeeded_count += 1
                else:
                    failed_count += 1
                _heartbeat("idle")
                if log_fn is not None:
                    log_fn(f"[{wid}] Finished sync chunk {sync_res['job_id']}: status={sync_res['status']}")
                if max_jobs is not None and len(processed) >= max_jobs:
                    break
                if once:
                    break

            res = process_one_job(root, worker_id=wid, lease_sec=lease_sec, pi_bin=pi_bin, log_fn=log_fn)
            if res is not None:
                processed.append(res)
                if res.get("status") in ("succeeded", "pending_merge"):
                    succeeded_count += 1
                else:
                    failed_count += 1
                _heartbeat("idle")
                if log_fn is not None:
                    if res.get("error_code"):
                        log_fn(f"[{wid}] Finished job {res['job_id']}: status={res['status']} ({res['error_code']}: {res.get('error')})")
                    else:
                        log_fn(f"[{wid}] Finished job {res['job_id']}: status={res['status']}")
                if max_jobs is not None and len(processed) >= max_jobs:
                    break
                if once:
                    break
            else:
                if once:
                    break
                _idle_wait(poll_interval)
    except KeyboardInterrupt:
        if log_fn is not None:
            log_fn(f"[{wid}] Interrupted, shutting down...")
    finally:
        if prev_sigterm is not None and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, prev_sigterm)
        upsert_worker_heartbeat(root, wid, status="stopped", meta=_meta())
        if log_fn is not None:
            log_fn(f"[{wid}] Stopped (processed {len(processed)} job(s))")

    return {"worker_id": wid, "processed_count": len(processed), "results": processed}


def normalize_server_url(raw: str) -> str:
    """Normalize `--server` input (e.g. `192.168.1.10:8765` or `192.168.1.10`) to an HTTP URL."""
    val = raw.strip().rstrip("/")
    if not val:
        raise KBError("INVALID_SERVER_URL", "Server URL cannot be empty.", exit_code=1)
    if not val.startswith(("http://", "https://")):
        val = f"http://{val}"
    if ":" not in val.split("://", 1)[1]:
        val = f"{val}:8765"
    return val


def run_remote_worker(
    server_url: str,
    *,
    worker_id: str | None = None,
    group_id: str | None = None,
    once: bool = False,
    max_jobs: int | None = None,
    poll_interval: float = 1.0,
    lease_sec: int = 120,
    pi_bin: str | None = None,
    log_fn: Callable[[str], None] | None = None,
    auth_token: str | None = None,
) -> dict[str, Any]:
    """Run an extraction worker against a remote `kb-cli web` server over HTTP."""
    import httpx

    base_url = normalize_server_url(server_url)
    cache_root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    server_key = hashlib.sha256(base_url.encode("utf-8")).hexdigest()
    agent_cwd = cache_root / "kb-cli" / "remote" / server_key / "kb"
    agent_cwd.mkdir(parents=True, exist_ok=True)
    token = (auth_token or os.environ.get("KB_CLI_WEB_TOKEN") or "").strip()
    host_slug = local_host_slug()
    started_at = utc_now_iso()
    processed: list[dict[str, Any]] = []
    succeeded_count = 0
    failed_count = 0

    with httpx.Client(
        base_url=base_url,
        timeout=30.0,
        headers={"X-KB-Token": token} if token else None,
    ) as client:
        if worker_id:
            wid = worker_id
        else:
            try:
                resp = client.get("/api/extraction/workers")
                resp.raise_for_status()
                wdata = resp.json()
                existing_workers = [w for g in (wdata.get("groups") or []) for w in (g.get("workers") or [])]
                wid = allocate_stable_worker_id_from_workers(existing_workers, host=host_slug)
                if not group_id:
                    group_id_resolved = f"standalone-{host_slug}"
                else:
                    group_id_resolved = group_id
            except Exception:
                wid = f"worker-{host_slug}-1"
                group_id_resolved = group_id or f"standalone-{host_slug}"
        if worker_id:
            group_id_resolved = group_id or f"standalone-{host_slug}"

        def _meta() -> dict[str, Any]:
            return {
                "group_id": group_id_resolved,
                "group_type": "tui" if group_id else "standalone",
                "host": host_slug,
                "pid": os.getpid(),
                "started_at": started_at,
                "processed_count": len(processed),
                "succeeded_count": succeeded_count,
                "failed_count": failed_count,
                "server": base_url,
            }

        def _post_hb(status: str, active_job_id: str | None = None) -> None:
            try:
                client.post(
                    "/api/extraction/workers/heartbeat",
                    json={
                        "worker_id": wid,
                        "status": status,
                        "active_job_id": active_job_id,
                        "meta": _meta(),
                    },
                )
            except Exception:
                pass

        _post_hb("idle")
        if log_fn is not None:
            log_fn(f"[{wid}] Started remote worker (server={base_url}, poll_interval={poll_interval}s)")

        try:
            while True:
                claim_resp = client.post(
                    "/api/extraction/workers/claim",
                    json={"worker_id": wid, "lease_sec": lease_sec},
                )
                claim_resp.raise_for_status()
                payload = claim_resp.json()
                job = payload.get("job")
                if not job:
                    _post_hb("idle")
                    if once:
                        break
                    time.sleep(poll_interval)
                    continue

                job_id = str(job["job_id"])
                lease_token = str(job["lease_token"])
                _post_hb("active", active_job_id=job_id)

                try:
                    with tempfile.TemporaryDirectory(prefix=f"kb-worker-{job_id}-") as tmpdir:
                        sdir = Path(tmpdir).resolve()
                        snapshot_files: dict[str, Path] = {}
                        for rel, text in (payload.get("snapshot_files") or {}).items():
                            dest = (sdir / rel).resolve()
                            if sdir not in dest.parents:
                                continue
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_text(text, encoding="utf-8")
                            snapshot_files[rel] = dest

                        inputs_map = load_snapshot_inputs(sdir)
                        taxonomy = payload.get("taxonomy") or {}
                        profile_meta = payload.get("profile") or {}
                        skill_paths = [
                            f".agents/skills/{sid}/SKILL.md" for sid in (profile_meta.get("skills") or [])
                        ]
                        skill_files = [snapshot_files[rel] for rel in skill_paths if rel in snapshot_files]
                        if not skill_files:
                            skill_files = [
                                snapshot_files[rel] for rel in (payload.get("skill_files") or []) if rel in snapshot_files
                            ]
                        agent_name = str(payload.get("agent") or "pi")
                        resolved_bin_override = pi_bin or (str(profile_meta.get("agent_bin") or "").strip() or None)
                        configured_model = str(profile_meta.get("model") or "openai/gpt-4o-mini")
                        configured_provider = str(profile_meta.get("provider") or "")

                        def _on_hb() -> None:
                            try:
                                client.post(
                                    f"/api/extraction/jobs/{job_id}/lease",
                                    json={
                                        "worker_id": wid,
                                        "lease_token": lease_token,
                                        "lease_sec": lease_sec,
                                    },
                                )
                            except Exception:
                                pass

                        agent_res = run_agent(
                            snapshot_dir=sdir,
                            cwd=agent_cwd,
                            model=configured_model,
                            prompt=str(profile_meta.get("prompt") or ""),
                            skill_files=skill_files,
                            timeout_sec=int(profile_meta.get("timeout_sec") or 1800),
                            agent_bin=resolved_bin_override,
                            agent=agent_name,
                            provider=configured_provider,
                            thinking=str(profile_meta.get("thinking") or ""),
                            system_prompt=str(profile_meta.get("system_prompt") or ""),
                            tools=str(profile_meta.get("tools") or ""),
                            validate_fn=lambda cand: assert_valid_candidate(cand, inputs_map, taxonomy),
                            max_repair_turns=2,
                            on_heartbeat=_on_hb,
                            heartbeat_interval_sec=max(1.0, min(15.0, lease_sec / 3.0)),
                        )
                        assert_valid_candidate(agent_res.candidate, inputs_map, taxonomy)

                        fin_resp = client.post(
                            f"/api/extraction/jobs/{job_id}/finish",
                            json={
                                "lease_token": lease_token,
                                "ok": True,
                                "candidate": agent_res.candidate,
                                "model": (
                                    f"{configured_provider}/{configured_model}"
                                    if configured_provider and "/" not in configured_model
                                    else configured_model
                                ),
                            },
                        )
                        fin_resp.raise_for_status()
                        res = fin_resp.json()
                        processed.append(res)
                        if res.get("status") in ("succeeded", "pending_merge"):
                            succeeded_count += 1
                        else:
                            failed_count += 1
                except AgentExecutionError as exc:
                    client.post(
                        f"/api/extraction/jobs/{job_id}/finish",
                        json={
                            "lease_token": lease_token,
                            "ok": False,
                            "error_code": exc.code,
                            "error_message": exc.message,
                            "transient": exc.transient,
                        },
                    )
                    failed_count += 1
                    processed.append({"job_id": job_id, "status": "failed", "error_code": exc.code, "error": exc.message})
                except Exception as exc:
                    client.post(
                        f"/api/extraction/jobs/{job_id}/finish",
                        json={
                            "lease_token": lease_token,
                            "ok": False,
                            "error_code": "WORKER_ERROR",
                            "error_message": str(exc),
                            "transient": False,
                        },
                    )
                    failed_count += 1
                    processed.append({"job_id": job_id, "status": "failed", "error_code": "WORKER_ERROR", "error": str(exc)})

                _post_hb("idle")
                if max_jobs is not None and len(processed) >= max_jobs:
                    break
                if once:
                    break
        except KeyboardInterrupt:
            if log_fn is not None:
                log_fn(f"[{wid}] Interrupted, shutting down...")
        finally:
            _post_hb("stopped")
            if log_fn is not None:
                log_fn(f"[{wid}] Stopped (processed {len(processed)} job(s))")

    return {"worker_id": wid, "processed_count": len(processed), "results": processed}


def merge_extraction_job(
    root: Path,
    *,
    doc_id: str,
    job_id: str,
    expected_revision: int | None = None,
    reject: bool = False,
) -> dict[str, Any]:
    """Apply or reject a pending_merge extraction job via kb-cli merge <doc_id> --job <job_id>."""
    job = get_job_status(root, job_id)
    if job["doc_id"] != doc_id:
        raise KBError(
            code="JOB_DOC_MISMATCH",
            message=f"Job '{job_id}' belongs to '{job['doc_id']}', not '{doc_id}'.",
            exit_code=EXIT_ERROR,
        )
    if job["status"] not in ("pending_merge", "queued", "running"):
        raise KBError(
            code="INVALID_JOB_STATE",
            message=f"Job '{job_id}' has status '{job['status']}' and cannot be merged.",
            exit_code=EXIT_ERROR,
        )

    if reject:
        finish_job_status(root, job_id=job_id, status="cancelled", phase="done")
        record_job_event(root, job_id, phase="done", event_type="rejected", message="Extraction candidate rejected.")
        return {"doc_id": doc_id, "job_id": job_id, "action": "reject_extraction", "revision": expected_revision}

    cand_path = Path(job["snapshot_dir"]) / "candidate.validated.json"
    if not cand_path.is_file():
        raise KBError(
            code="CANDIDATE_NOT_FOUND",
            message=f"Validated candidate not found for job '{job_id}'.",
            exit_code=EXIT_ERROR,
        )
    candidate = json.loads(cand_path.read_text(encoding="utf-8"))
    res = apply_validated_candidate(
        root,
        doc_id=doc_id,
        job=job,
        candidate=candidate,
        expected_revision=expected_revision,
        respect_lock=False,
    )
    if res.get("status") == "superseded":
        if res.get("reason") == "reference_version_mismatch":
            message = (
                f"Extraction job '{job_id}' is superseded because cited reference document(s) "
                f"{', '.join(res.get('references') or [])} changed, were deprecated, or were deleted."
            )
        else:
            message = f"Extraction job '{job_id}' is superseded because base document '{doc_id}' changed."
        raise KBError(
            code="VERSION_CONFLICT",
            message=message,
            exit_code=EXIT_MERGE_CONFLICT,
            details=res,
        )
    return {"doc_id": doc_id, "job_id": job_id, "action": "merge_extraction", **res}
