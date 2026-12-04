"""Synchronize sources, validate candidate documents, and then publish and index."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.search.index import run_index
from kb_cli.core.pipeline.ingest import ingest_items
from kb_cli.core.pipeline.meta import apply_meta_items
from kb_cli.core.pipeline.normalize import normalize_items
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state
from kb_cli.core.pipeline.sync import apply_pending_deprecation, sync_sources


def run_pipeline(
    root: Path,
    *,
    source_id: str | None = None,
    full: bool = False,
    with_llm: bool = False,
    profile: str | None = None,
    on_stage: Callable[[str, int, str, dict[str, Any] | None], None] | None = None,
) -> dict[str, Any]:
    """Run source governance and optionally enqueue extraction after indexing."""
    def _emit(stage: str, progress: int, message: str, detail: dict[str, Any] | None = None) -> None:
        if on_stage is not None:
            on_stage(stage, progress, message, detail)

    _emit("sync", 5, f"开始同步数据源 ({'全量' if full else '增量'})...", None)
    sync_rep = sync_sources(root, source_id=source_id, full=full, defer_doc_writes=True)
    _emit(
        "sync", 20,
        f"数据源同步完成：入队 {sync_rep['total_queued']} 个文件，不支持 {len(sync_rep['unsupported'])} 个",
        sync_rep,
    )

    result: dict[str, Any] = {"sync": sync_rep}
    scratch_parent = root / ".kb-cli"
    scratch_parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="sync-stage-", dir=scratch_parent) as work_dir:
        staging_root = Path(work_dir)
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
