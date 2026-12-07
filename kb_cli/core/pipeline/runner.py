"""Synchronize sources, validate candidate documents, and then publish and index."""

from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable

from kb_cli.core.config import load_config
from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.extraction.queue import has_online_local_workers
from kb_cli.core.pipeline.sync_queue import (
    enqueue_sync_chunks,
    enqueue_sync_index_job,
    get_sync_chunk_status,
    get_sync_chunks_status,
    supersede_stale_sync_chunks,
)
from kb_cli.core.lock import workspace_lock
from kb_cli.core.search.index import run_index
from kb_cli.core.pipeline.ingest import ingest_items
from kb_cli.core.pipeline.meta import apply_meta_items
from kb_cli.core.pipeline.normalize import normalize_items
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state
from kb_cli.core.pipeline.sync import apply_pending_deprecations, sync_sources


def process_batch(
    root: Path,
    *,
    source_id: str | None = None,
    source_keys: list[str] | None = None,
    full: bool = False,
) -> dict[str, Any]:
    """Process a batch of source_keys: ingest -> normalize -> meta/validate (locked)."""
    scratch_parent = root / ".kb-cli"
    scratch_parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="sync-chunk-", dir=scratch_parent) as work_dir:
        staging_root = Path(work_dir)
        source_file_updates: dict[str, dict[str, Any]] = {}
        ingest_rep = ingest_items(
            root,
            source_id=source_id,
            source_keys=set(source_keys) if source_keys is not None else None,
            full=full,
            staging_root=staging_root,
            defer_deprecation=True,
            save_state=False,
            source_file_updates=source_file_updates,
        )
        norm_rep = normalize_items(root, doc_ids=set(ingest_rep["doc_ids"]), staging_root=staging_root)
        with workspace_lock(root, exclusive=True):
            state = load_sync_state(root)
            for sid, files in source_file_updates.items():
                state["sources"][sid].setdefault("files", {}).update(files)
            if not norm_rep["doc_ids"]:
                save_sync_state(root, state)
            try:
                meta_rep = apply_meta_items(
                    root,
                    doc_ids=set(norm_rep["doc_ids"]),
                    staging_root=staging_root,
                    mark_committing=True,
                    validate=True,
                    state=state,
                )
            except KBError as exc:
                if exc.code == "VALIDATION_FAILED":
                    _record_sync_error(root, source_id, exc.message)
                    exc.details = {
                        **(exc.details or {}),
                        "ingest": ingest_rep,
                        "normalize": norm_rep,
                        "validate": exc.details,
                    }
                raise
        validation = meta_rep.pop("validation")
        return {
            "ingest": ingest_rep,
            "normalize": norm_rep,
            "meta": meta_rep,
            "validate": validation,
        }


process_sync_chunk = process_batch


def _collect_pending_source_keys(root: Path, *, source_id: str | None) -> list[str]:
    state = load_sync_state(root)
    keys: list[str] = []
    for sid, src_state in (state.get("sources") or {}).items():
        if source_id is not None and sid != source_id:
            continue
        for skey, frec in (src_state.get("files") or {}).items():
            if frec.get("status") == "deleted":
                continue
            units = frec.get("units") or {}
            has_incomplete_unit = any(
                u.get("status") in ("pending", "committing", "failed")
                for u in units.values()
            )
            if frec.get("status") in ("pending", "committing", "failed") or has_incomplete_unit:
                keys.append(skey)
    return keys


def _merge_chunk_reports(chunk_results: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    ingest_rep: dict[str, Any] = {"processed": 0, "redactions": 0, "doc_ids": [], "failed": [], "skipped_units": 0, "deprecated_units": 0}
    norm_rep: dict[str, Any] = {"normalized": 0, "doc_ids": []}
    meta_rep: dict[str, Any] = {"updated": [], "proposed": []}
    violations: list[dict[str, Any]] = []
    checked_docs = 0
    for res in chunk_results:
        ing = res.get("ingest") or {}
        ingest_rep["processed"] += int(ing.get("processed") or 0)
        ingest_rep["redactions"] += int(ing.get("redactions") or 0)
        ingest_rep["doc_ids"].extend(ing.get("doc_ids") or [])
        ingest_rep["failed"].extend(ing.get("failed") or [])
        ingest_rep["skipped_units"] += int(ing.get("skipped_units") or 0)
        ingest_rep["deprecated_units"] += int(ing.get("deprecated_units") or 0)
        nrm = res.get("normalize") or {}
        norm_rep["normalized"] += int(nrm.get("normalized") or 0)
        norm_rep["doc_ids"].extend(nrm.get("doc_ids") or [])
        m = res.get("meta") or {}
        meta_rep["updated"].extend(m.get("updated") or [])
        meta_rep["proposed"].extend(m.get("proposed") or [])
        v = res.get("validate") or {}
        violations.extend(v.get("violations") or [])
        checked_docs += int(v.get("checked_docs") or 0)
    val_rep: dict[str, Any] = {
        "checked_docs": checked_docs,
        "passed": len(violations) == 0,
        "violation_count": len(violations),
        "violations": violations,
    }
    return ingest_rep, norm_rep, meta_rep, val_rep


def _record_sync_error(root: Path, source_id: str | None, message: str) -> None:
    """Best-effort write-back of a pipeline failure into sync-state for `source status`."""
    try:
        state = load_sync_state(root)
        changed = False
        for sid, src_state in (state.get("sources") or {}).items():
            if source_id is None or sid == source_id:
                src_state["last_error"] = message
                changed = True
        if changed:
            save_sync_state(root, state)
    except Exception:
        pass


def run_pipeline(
    root: Path,
    *,
    source_id: str | None = None,
    full: bool = False,
    with_llm: bool = False,
    profile: str | None = None,
    use_workers: bool = True,
    on_stage: Callable[[str, int, str, dict[str, Any] | None], None] | None = None,
) -> dict[str, Any]:
    """Run source governance and optionally enqueue extraction after indexing."""
    def _emit(stage: str, progress: int, message: str, detail: dict[str, Any] | None = None) -> None:
        if on_stage is not None:
            on_stage(stage, progress, message, detail)

    _emit("sync", 5, f"开始同步数据源 ({'全量' if full else '增量'})...", None)
    with workspace_lock(root, exclusive=True):
        sync_rep = sync_sources(root, source_id=source_id, full=full, defer_doc_writes=True)
        pending_keys = _collect_pending_source_keys(root, source_id=source_id)
    _emit(
        "sync", 20,
        f"数据源同步完成：入队 {sync_rep['total_queued']} 个文件，不支持 {len(sync_rep['unsupported'])} 个",
        sync_rep,
    )

    result: dict[str, Any] = {"sync": sync_rep}
    cfg = load_config(root)
    chunk_size = max(1, int((cfg.get("pipeline") or {}).get("chunk_size") or 50))
    has_workers = use_workers and has_online_local_workers(root)
    workers_online = bool(pending_keys) and has_workers
    sjob_id = f"sync_{uuid.uuid4().hex[:10]}"

    if pending_keys and (workers_online or len(pending_keys) > chunk_size):
        chunks = [pending_keys[i : i + chunk_size] for i in range(0, len(pending_keys), chunk_size)]
        total_chunks = len(chunks)
        chunk_results: list[dict[str, Any]] = []
        if workers_online:
            supersede_stale_sync_chunks(root, source_id=source_id, exclude_sync_job_id=sjob_id)
            enqueue_sync_chunks(root, sync_job_id=sjob_id, source_id=source_id, chunks=chunks)
            _emit("ingest", 25, f"已切分为 {total_chunks} 个分块（每块 {chunk_size} 条），派发至 Worker 并行处理...", {"chunks": total_chunks, "chunk_size": chunk_size})
            last_done = -1
            timeout_sec = float((cfg.get("pipeline") or {}).get("chunk_timeout_sec") or 1800)
            deadline = time.monotonic() + timeout_sec
            offline_since: float | None = None
            next_liveness_check = 0.0
            while True:
                rows = get_sync_chunks_status(root, sjob_id)
                done_rows = [r for r in rows if r["status"] in ("succeeded", "failed")]
                if len(done_rows) != last_done:
                    last_done = len(done_rows)
                    deadline = time.monotonic() + timeout_sec
                    pct = 25 + int(57 * len(done_rows) / max(1, total_chunks))
                    _emit("ingest", pct, f"Worker 分块同步进度：{len(done_rows)}/{total_chunks} 块完成", None)
                if len(done_rows) >= total_chunks:
                    failed_chunks = [r for r in done_rows if r["status"] == "failed"]
                    if failed_chunks:
                        first_err = failed_chunks[0]
                        err_res = first_err.get("result") or {}
                        err_code = str(err_res.get("error_code") or "SYNC_CHUNK_FAILED")
                        message = str(
                            first_err.get("error_message")
                            or err_res.get("error_message")
                            or "Sync chunk failed on worker."
                        )
                        err_details = {**result, **(err_res.get("error_details") or {})}
                        _record_sync_error(root, source_id, message)
                        raise KBError(
                            code=err_code,
                            message=message,
                            exit_code=int(err_res.get("error_exit_code") or 1),
                            details=err_details,
                        )
                    chunk_results = [r["result"] for r in done_rows]
                    break

                now = time.monotonic()
                if now > deadline:
                    pending = [r["chunk_index"] for r in rows if r["status"] not in ("succeeded", "failed")]
                    message = (
                        f"分块同步超时：{len(done_rows)}/{total_chunks} 块完成，"
                        f"{timeout_sec:.0f}s 内无新进展（剩余分块 {sorted(pending)}）。"
                    )
                    _record_sync_error(root, source_id, message)
                    raise KBError(code="SYNC_CHUNK_TIMEOUT", message=message, details=result)

                # Fail fast when every worker disappeared mid-flight; chunks would otherwise
                # sit in `running` until their lease expires and nobody picks them up.
                if now >= next_liveness_check:
                    next_liveness_check = now + 5.0
                    if has_online_local_workers(root):
                        offline_since = None
                    elif offline_since is None:
                        offline_since = now
                    elif now - offline_since >= 30.0:
                        pending = [r["chunk_index"] for r in rows if r["status"] not in ("succeeded", "failed")]
                        message = (
                            f"Worker 全部离线，分块同步中止：{len(done_rows)}/{total_chunks} 块完成"
                            f"（剩余分块 {sorted(pending)}）。请重启 worker 后重试。"
                        )
                        _record_sync_error(root, source_id, message)
                        raise KBError(code="SYNC_CHUNK_WORKERS_GONE", message=message, details=result)
                time.sleep(0.4)
        else:
            _emit("ingest", 25, f"已切分为 {total_chunks} 个分块（每块 {chunk_size} 条），本地并行处理...", {"chunks": total_chunks, "chunk_size": chunk_size})
            with ThreadPoolExecutor(max_workers=min(4, total_chunks)) as pool:
                futs = [pool.submit(process_batch, root, source_id=source_id, source_keys=c, full=full) for c in chunks]
                done_cnt = 0
                for fut in as_completed(futs):
                    chunk_results.append(fut.result())
                    done_cnt += 1
                    pct = 25 + int(57 * done_cnt / max(1, total_chunks))
                    _emit("ingest", pct, f"分块同步进度：{done_cnt}/{total_chunks} 块完成", None)

        ingest_rep, norm_rep, meta_rep, val_rep = _merge_chunk_reports(chunk_results)
        failed_count = len(ingest_rep["failed"])
        result["ingest"] = ingest_rep
        result["normalize"] = norm_rep
        result["validate"] = val_rep
        result["meta"] = meta_rep
    else:
        _emit("ingest", 25, "开始解析文档与代码符号...", None)
        batch_res = (
            process_batch(root, source_id=source_id, source_keys=pending_keys, full=full)
            if pending_keys
            else None
        )
        ingest_rep, norm_rep, meta_rep, val_rep = _merge_chunk_reports([batch_res] if batch_res else [])
        failed_count = len(ingest_rep["failed"])
        result["ingest"] = ingest_rep
        result["normalize"] = norm_rep
        result["validate"] = val_rep
        result["meta"] = meta_rep

    _emit("meta", 82, f"通过校验：更新 {len(meta_rep['updated'])} 篇，待合并 {len(meta_rep['proposed'])} 篇", meta_rep)

    with workspace_lock(root, exclusive=True):
        state = load_sync_state(root)
        sources = {
            sid: src_state for sid, src_state in state["sources"].items()
            if source_id is None or sid == source_id
        }
        deprecated = 0
        for src_state in sources.values():
            deprecated += apply_pending_deprecations(root, src_state)
        meta_rep["deprecated"] = deprecated
        if failed_count and not (meta_rep["updated"] or meta_rep["proposed"] or deprecated):
            raise KBError(code="INGEST_FAILED", message=f"{failed_count} input file(s) failed to parse.", details=result)

    _emit("index", 92, "开始更新检索索引与 AST...", None)
    if has_workers:
        supersede_stale_sync_chunks(root, source_id=source_id, exclude_sync_job_id=sjob_id)
        idx_chunk_id = enqueue_sync_index_job(root, sync_job_id=sjob_id, source_id=source_id)
        timeout_sec = float((cfg.get("pipeline") or {}).get("chunk_timeout_sec") or 1800)
        deadline = time.monotonic() + timeout_sec
        offline_since: float | None = None
        next_liveness_check = 0.0
        while True:
            st_row = get_sync_chunk_status(root, idx_chunk_id)
            if st_row and st_row["status"] == "succeeded":
                result["index"] = st_row.get("result") or {}
                break
            if st_row and st_row["status"] == "failed":
                err_res = st_row.get("result") or {}
                raise KBError(
                    code=str(err_res.get("error_code") or "INDEX_JOB_FAILED"),
                    message=str(st_row.get("error_message") or err_res.get("error_message") or "Index job failed on worker."),
                    details=result,
                )
            now_m = time.monotonic()
            if now_m >= next_liveness_check:
                next_liveness_check = now_m + 3.0
                if has_online_local_workers(root):
                    offline_since = None
                else:
                    if offline_since is None:
                        offline_since = now_m
                    elif now_m - offline_since >= 15.0:
                        raise KBError(
                            code="SYNC_WORKERS_OFFLINE",
                            message="All local workers went offline while waiting for index job.",
                            details=result,
                        )
            if now_m > deadline:
                raise KBError(code="SYNC_INDEX_TIMEOUT", message="Timed out waiting for worker to finish index.", details=result)
            time.sleep(0.5)
    else:
        with workspace_lock(root, exclusive=True):
            result["index"] = run_index(root, rebuild=False)
    _emit("index", 100, "索引与目录更新完成", result["index"])

    with workspace_lock(root, exclusive=True):
        state = load_sync_state(root)
        sources = {
            sid: src_state for sid, src_state in state["sources"].items()
            if source_id is None or sid == source_id
        }

        proposed_set = set(meta_rep["proposed"])
        updated_set = set(meta_rep["updated"])
        pending_statuses = ("pending", "committing", "failed")
        now = utc_now_iso()
        for src_state in sources.values():
            files_map = src_state.get("files") or {}
            for frec in files_map.values():
                units = frec.get("units") or {}
                for urec in units.values():
                    did = urec.get("doc_id")
                    if did in proposed_set:
                        urec["status"] = "pending_merge"
                        urec["updated_at"] = now
                    elif urec.get("status") == "committing" and did in updated_set:
                        urec["status"] = "done"
                        urec["error"] = None
                        urec["updated_at"] = now

                if units:
                    unit_statuses = [u.get("status") for u in units.values()]
                    if any(st == "pending_merge" for st in unit_statuses):
                        frec["status"] = "pending_merge"
                        frec["updated_at"] = now
                    elif frec.get("status") != "deleted" and not any(st in pending_statuses for st in unit_statuses):
                        frec["status"] = "done"
                        frec["error"] = None
                        frec["updated_at"] = now
                else:
                    did = frec.get("doc_id")
                    if did in proposed_set:
                        frec["status"] = "pending_merge"
                        frec["updated_at"] = now
                    elif frec.get("status") == "committing" and did in updated_set:
                        frec["status"] = "done"
                        frec["error"] = None
                        frec["updated_at"] = now

            has_pending = any(
                frec.get("status") in pending_statuses
                or any(u.get("status") in pending_statuses for u in (frec.get("units") or {}).values())
                for frec in files_map.values()
            )
            if not has_pending and src_state.get("fetched_commit_sha"):
                src_state["processed_commit_sha"] = src_state["fetched_commit_sha"]

        save_sync_state(root, state)

    extraction_rep: dict[str, Any] | None = None
    if with_llm and not proposed_set:
        from kb_cli.core.extraction.queue import submit_job

        candidate_doc_ids: list[str] = []
        for sid, src_state in (state.get("sources") or {}).items():
            if source_id and sid != source_id:
                continue
            for frec in (src_state.get("files") or {}).values():
                for urec in (frec.get("units") or {}).values():
                    if urec.get("status") == "done" and urec.get("doc_id"):
                        candidate_doc_ids.append(urec["doc_id"])

        enh_results: list[dict[str, Any]] = []
        submitted_count = 0
        for did in candidate_doc_ids:
            try:
                res = submit_job(root, doc_id=did, profile_id=profile, skip_if_current=True)
                if res.get("accepted"):
                    submitted_count += 1
                enh_results.append(res)
            except Exception as exc:
                enh_results.append({"doc_id": did, "accepted": False, "reason": "error", "error": str(exc)})
        extraction_rep = {"submitted": submitted_count, "results": enh_results}

    if extraction_rep is not None:
        result["extraction"] = extraction_rep

    if failed_count:
        raise KBError(
            code="INGEST_FAILED",
            message=f"{failed_count} input file(s) failed to parse. Valid documents were processed.",
            details=result,
        )

    if proposed_set:
        raise KBError(
            code="HUMAN_LOCK_CONFLICT",
            message=f"Pending human-lock merge conflicts for doc(s): {', '.join(sorted(proposed_set))}. Run 'kb-cli merge'.",
            exit_code=EXIT_MERGE_CONFLICT,
            details=result,
        )

    return result
