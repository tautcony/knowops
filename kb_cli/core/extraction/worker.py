"""Extraction worker and controlled publish/merge execution."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from kb_cli.core.doc_utils import find_doc_dir, utc_now_iso
from kb_cli.core.extraction.agent_adapter import AgentExecutionError, extract_text_from_content, run_agent
from kb_cli.core.extraction.queue import (
    claim_next_job,
    finish_job_status,
    get_job_status,
    record_job_event,
    renew_lease,
    requeue_or_fail_job,
    update_job_phase,
    upsert_job_event,
    upsert_worker_heartbeat,
)
from kb_cli.core.extraction.state import (
    compute_base_fingerprint,
    compute_extraction_output_hash,
    strip_extraction_section,
)
from kb_cli.core.extraction.validator import (
    assert_valid_candidate,
    load_snapshot_inputs,
    render_extraction_section,
)
from kb_cli.core.envelope import EXIT_ERROR, EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.index import run_index
from kb_cli.core.lock import workspace_lock
from kb_cli.core.meta import extract_sections


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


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
        "applied_at": applied_at,
    }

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
    if log_fn is not None:
        log_fn(f"[{worker_id}] Claimed job {job_id} (doc={job['doc_id']}, profile={job['profile_id']}, attempt={job['attempt']}/{job['max_attempts']})")
    lease_token = job["lease_token"]
    sdir = Path(job["snapshot_dir"])

    try:
        profile_meta = json.loads((sdir / "profile.json").read_text(encoding="utf-8"))
        skill_files = [sdir / ".agents" / "skills" / sid / "SKILL.md" for sid in (profile_meta.get("skills") or [])]

        agent_name = str(profile_meta.get("agent") or "acp")
        update_job_phase(root, job_id=job_id, lease_token=lease_token, phase="agent_exec")
        record_job_event(root, job_id, phase="agent_exec", event_type="started", message=f"Starting {agent_name} agent.")

        turn_state: dict[str, Any] = {
            "turn": 1,
            "event_id": None,
            "text_chunks": [],
            "thinking_chars": 0,
            "usage": None,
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
            upsert_worker_heartbeat(root, worker_id, status="active")
            ev_type = str(ev.get("type") or "event")

            if ev_type == "turn_start":
                _flush_turn(force=True)
                turn_state["turn"] = int(turn_state["turn"]) + 1
                turn_state["event_id"] = None
                turn_state["text_chunks"] = []
                turn_state["thinking_chars"] = 0
                return

            if ev_type == "message_update":
                if isinstance(ev.get("usage"), dict):
                    turn_state["usage"] = ev["usage"]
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
                if isinstance(msg_obj, dict):
                    final_txt = extract_text_from_content(msg_obj.get("content")).strip()
                    if final_txt:
                        turn_state["text_chunks"] = [final_txt]
                _flush_turn(force=True)
                turn_state["event_id"] = None
                turn_state["text_chunks"] = []
                turn_state["thinking_chars"] = 0
                turn_state["usage"] = None
                return

            if ev_type == "turn_end":
                _flush_turn(force=True)
                turn_state["event_id"] = None
                turn_state["text_chunks"] = []
                turn_state["thinking_chars"] = 0
                turn_state["usage"] = None
                return

            if ev_type == "agent_end":
                _flush_turn(force=True)
                n_msgs = len(ev.get("messages") or [])
                record_job_event(root, job_id, phase="agent_exec", event_type="agent_end", message=f"Agent finished ({n_msgs} messages).")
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
            upsert_worker_heartbeat(root, worker_id, status="active")

        resolved_bin_override = pi_bin or (str(profile_meta.get("agent_bin") or "").strip() or None)
        agent_res = run_agent(
            snapshot_dir=sdir,
            model=str(profile_meta.get("model") or "openai/gpt-4o-mini"),
            prompt=str(profile_meta.get("prompt") or ""),
            skill_files=skill_files,
            timeout_sec=int(profile_meta.get("timeout_sec") or 1800),
            agent_bin=resolved_bin_override,
            agent=agent_name,
            provider=str(profile_meta.get("provider") or ""),
            thinking=str(profile_meta.get("thinking") or ""),
            system_prompt=str(profile_meta.get("system_prompt") or ""),
            tools=str(profile_meta.get("tools") or ""),
            on_event=_on_ev,
            on_heartbeat=_on_hb,
            heartbeat_interval_sec=max(1.0, min(15.0, lease_sec / 3.0)),
        )

        # Ensure no tool_call remains marked 'running' after agent finishes
        for tc_id, entry in turn_state["tool_calls"].items():
            if entry.get("status") == "running":
                entry["status"] = "done"
                args_str = json.dumps(entry["args"], ensure_ascii=False) if entry["args"] is not None else "{}"
                lines_md = [f"**Tool `{entry['tool'] or 'unknown'}`** (`done`)", f"- Args: `{args_str[:300]}`"]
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
                        "status": "done",
                        "args": entry["args"],
                        "result_preview": entry["result"][:500] if entry["result"] else "",
                    },
                    event_id=entry["event_id"],
                )

        update_job_phase(root, job_id=job_id, lease_token=lease_token, phase="validate")
        inputs_map = load_snapshot_inputs(sdir)
        assert_valid_candidate(agent_res.candidate, inputs_map)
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


def run_worker(
    root: Path,
    *,
    worker_id: str | None = None,
    once: bool = False,
    max_jobs: int | None = None,
    poll_interval: float = 1.0,
    lease_sec: int = 120,
    pi_bin: str | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run extraction worker loop (or single pass when once=True)."""
    wid = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
    processed: list[dict[str, Any]] = []
    if log_fn is not None:
        log_fn(f"[{wid}] Started (workspace={root}, poll_interval={poll_interval}s, lease_sec={lease_sec}s)")

    try:
        while True:
            res = process_one_job(root, worker_id=wid, lease_sec=lease_sec, pi_bin=pi_bin, log_fn=log_fn)
            if res is not None:
                processed.append(res)
                if log_fn is not None:
                    if res.get("error_code"):
                        log_fn(f"[{wid}] Finished job {res['job_id']}: status={res['status']} ({res['error_code']}: {res.get('error')})")
                    else:
                        log_fn(f"[{wid}] Finished job {res['job_id']}: status={res['status']}")
                if max_jobs is not None and len(processed) >= max_jobs:
                    break
                if once:
                    continue
            else:
                if once:
                    break
                time.sleep(poll_interval)
    except KeyboardInterrupt:
        if log_fn is not None:
            log_fn(f"[{wid}] Interrupted, shutting down...")
    finally:
        upsert_worker_heartbeat(root, wid, status="stopped")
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
        raise KBError(
            code="VERSION_CONFLICT",
            message=f"Extraction job '{job_id}' is superseded because base document '{doc_id}' changed.",
            exit_code=EXIT_MERGE_CONFLICT,
            details=res,
        )
    return {"doc_id": doc_id, "job_id": job_id, "action": "merge_extraction", **res}
