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
from kb_cli.core.extraction.queue import (
    enqueue_sync_chunks,
    get_sync_chunks_status,
    has_online_local_workers,
)
from kb_cli.core.lock import workspace_lock
from kb_cli.core.search.index import run_index
from kb_cli.core.pipeline.ingest import ingest_items
from kb_cli.core.pipeline.meta import apply_meta_items
from kb_cli.core.pipeline.normalize import normalize_items
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state
from kb_cli.core.pipeline.sync import apply_pending_deprecation, sync_sources


def process_sync_chunk(
    root: Path,
    *,
    source_id: str | None = None,
    source_keys: list[str],
) -> dict[str, Any]:
    """Process one chunk of source_keys: ingest -> normalize (parallel) -> meta/validate (locked)."""
    scratch_parent = root / ".kb-cli"
    scratch_parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="sync-chunk-", dir=scratch_parent) as work_dir:
        staging_root = Path(work_dir)
        ingest_rep = ingest_items(
            root,
            source_id=source_id,
            source_keys=set(source_keys),
            staging_root=staging_root,
            defer_deprecation=True,
            save_state=False,
        )
        norm_rep = normalize_items(root, doc_ids=set(ingest_rep["doc_ids"]), staging_root=staging_root)
        with workspace_lock(root, exclusive=True):
            meta_rep = apply_meta_items(
                root,
                doc_ids=set(norm_rep["doc_ids"]),
                staging_root=staging_root,
                mark_committing=True,
                validate=True,
            )
            if ingest_rep["failed"]:
                failed_paths = {f["path"]: f["error"] for f in ingest_rep["failed"]}
                state = load_sync_state(root)
                for sid, src_state in (state.get("sources") or {}).items():
                    if source_id is not None and sid != source_id:
                        continue
                    for skey in source_keys:
                        item = (src_state.get("items") or {}).get(skey)
                        if item and item.get("rel_path") in failed_paths:
                            item["status"] = "failed"
                            item["error"] = failed_paths[item["rel_path"]]
                            item["updated_at"] = utc_now_iso()
                save_sync_state(root, state)
        validation = meta_rep.pop("validation")
        return {
            "ingest": ingest_rep,
            "normalize": norm_rep,
            "meta": meta_rep,
            "validate": validation,
        }


def _collect_pending_source_keys(root: Path, *, source_id: str | None) -> list[str]:
    state = load_sync_state(root)
    keys: list[str] = []
    for sid, src_state in (state.get("sources") or {}).items():
        if source_id is not None and sid != source_id:
            continue
        for skey, item in (src_state.get("items") or {}).items():
            if item.get("parent_source_key"):
                continue
            if item.get("status") not in ("pending", "committing", "failed"):
                continue
            keys.append(skey)
    return keys


def _merge_chunk_reports(chunk_results: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    ingest_rep: dict[str, Any] = {"processed": 0, "redactions": 0, "doc_ids": [], "failed": [], "skipped_units": 0, "deprecated_units": 0}
    norm_rep: dict[str, Any] = {"normalized": 0, "doc_ids": []}
    meta_rep: dict[str, Any] = {"updated": [], "proposed": []}
    val_rep: dict[str, Any] = {"errors": [], "warnings": [], "checked": 0}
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
        val_rep["errors"].extend(v.get("errors") or [])
        val_rep["warnings"].extend(v.get("warnings") or [])
        val_rep["checked"] += int(v.get("checked") or 0)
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
    workers_online = bool(pending_keys) and use_workers and has_online_local_workers(root)

    if pending_keys and (workers_online or len(pending_keys) > chunk_size):
        chunks = [pending_keys[i : i + chunk_size] for i in range(0, len(pending_keys), chunk_size)]
        total_chunks = len(chunks)
        chunk_results: list[dict[str, Any]] = []
        if workers_online:
            sjob_id = f"sync_{uuid.uuid4().hex[:10]}"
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
                        message = failed_chunks[0].get("error_message") or "Sync chunk failed on worker."
                        _record_sync_error(root, source_id, message)
                        raise KBError(code="SYNC_CHUNK_FAILED", message=message, details=result)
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
                futs = [pool.submit(process_sync_chunk, root, source_id=source_id, source_keys=c) for c in chunks]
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
        scratch_parent = root / ".kb-cli"
        scratch_parent.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="sync-stage-", dir=scratch_parent) as work_dir:
            staging_root = Path(work_dir)
            with workspace_lock(root, exclusive=True):
                _emit("ingest", 25, "开始解析文档与代码符号...", None)
                ingest_rep = ingest_items(
                    root, source_id=source_id, staging_root=staging_root, defer_deprecation=True,
                )
                result["ingest"] = ingest_rep
                failed_count = len(ingest_rep["failed"])
                _emit("ingest", 45, f"文档解析完成：生成 {ingest_rep['processed']} 篇，失败 {failed_count} 个文件", ingest_rep)

                _emit("normalize", 50, "开始内容标准化...", None)
                norm_rep = normalize_items(root, doc_ids=set(ingest_rep["doc_ids"]), staging_root=staging_root)
                result["normalize"] = norm_rep
                _emit("normalize", 60, "内容标准化完成", norm_rep)

                _emit("validate", 65, "校验待提交文档及知识库...", None)
                try:
                    meta_rep = apply_meta_items(
                        root, doc_ids=set(norm_rep["doc_ids"]), staging_root=staging_root,
                        mark_committing=True, validate=True,
                    )
                except KBError as exc:
                    if exc.code == "VALIDATION_FAILED":
                        state = load_sync_state(root)
                        for sid, src_state in state["sources"].items():
                            if source_id is None or sid == source_id:
                                src_state["last_error"] = exc.message
                        save_sync_state(root, state)
                        exc.details = {**exc.details, **result, "validate": exc.details}
                    raise
                result["validate"] = meta_rep.pop("validation")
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
            for item in (src_state.get("items") or {}).values():
                if item.get("status") == "deleted" and item.get("deprecation_pending"):
                    apply_pending_deprecation(root, item)
                    deprecated += 1
        meta_rep["deprecated"] = deprecated
        if failed_count and not (meta_rep["updated"] or meta_rep["proposed"] or deprecated):
            raise KBError(code="INGEST_FAILED", message=f"{failed_count} input file(s) failed to parse.", details=result)

        _emit("index", 92, "开始更新检索索引与 CodeGraph...", None)
        result["index"] = run_index(root, rebuild=False)
        _emit("index", 100, "索引与目录更新完成", result["index"])

        proposed_set = set(meta_rep["proposed"])
        updated_set = set(meta_rep["updated"])
        pending_statuses = ("pending", "committing", "failed")
        for src_state in sources.values():
            items = src_state.get("items") or {}
            pending_parents = set()
            for item in items.values():
                did = item.get("doc_id")
                if did in proposed_set:
                    item["status"] = "pending_merge"
                    item["updated_at"] = utc_now_iso()
                elif item.get("status") == "committing" and did in updated_set:
                    item["status"] = "done"
                    item["error"] = None
                    item["updated_at"] = utc_now_iso()
                parent_key = item.get("parent_source_key")
                if parent_key and item.get("status") in pending_statuses:
                    pending_parents.add(parent_key)

            for key, item in items.items():
                if item.get("is_split_parent") and item.get("status") == "pending" and key not in pending_parents:
                    item["status"] = "done"
            has_pending = any(item.get("status") in pending_statuses for item in items.values())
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
            for item in (src_state.get("items") or {}).values():
                if item.get("is_split_parent"):
                    continue
                if item.get("status") == "done" and item.get("doc_id"):
                    candidate_doc_ids.append(item["doc_id"])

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
