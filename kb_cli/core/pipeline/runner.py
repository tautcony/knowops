"""End-to-end deterministic governance pipeline: sync -> ingest -> normalize -> meta -> validate -> index."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.envelope import EXIT_MERGE_CONFLICT, KBError
from kb_cli.core.search.index import run_index
from kb_cli.core.pipeline.ingest import ingest_items
from kb_cli.core.pipeline.meta import apply_meta_items
from kb_cli.core.pipeline.normalize import normalize_items
from kb_cli.core.pipeline.sources import load_sync_state, save_sync_state
from kb_cli.core.pipeline.sync import sync_sources
from kb_cli.core.pipeline.validate import validate_docs


def run_pipeline(
    root: Path,
    *,
    source_id: str | None = None,
    full: bool = False,
    with_llm: bool = False,
    profile: str | None = None,
    on_stage: Callable[[str, int, str, dict[str, Any] | None], None] | None = None,
) -> dict[str, Any]:
    """Execute sync -> ingest -> normalize -> meta -> validate -> index (and optional --with-llm enqueue)."""
    def _emit(stage: str, progress: int, message: str, detail: dict[str, Any] | None = None) -> None:
        if on_stage is not None:
            on_stage(stage, progress, message, detail)

    _emit("sync", 5, f"开始同步数据源 ({'全量' if full else '增量'})...", None)
    sync_rep = sync_sources(root, source_id=source_id, full=full)
    _emit(
        "sync",
        20,
        f"数据源同步完成：入队 {sync_rep.get('total_queued', 0)} 个文件，不支持 {len(sync_rep.get('unsupported') or [])} 个",
        sync_rep,
    )

    _emit("ingest", 25, "开始解析文档与代码符号...", None)
    ingest_rep = ingest_items(root, changed=True)
    _emit(
        "ingest",
        45,
        f"文档解析完成：处理 {len(ingest_rep.get('ingested') or [])} 个文档",
        ingest_rep,
    )

    _emit("normalize", 50, "开始内容标准化...", None)
    norm_rep = normalize_items(root, changed=True)
    _emit("normalize", 60, "内容标准化完成", norm_rep)

    _emit("meta", 65, "开始写入元数据与发布...", None)
    meta_rep = apply_meta_items(root, changed=True, mark_committing=True)
    _emit(
        "meta",
        78,
        f"元数据发布完成：更新 {len(meta_rep.get('updated') or [])} 个，待合并 {len(meta_rep.get('proposed') or [])} 个",
        meta_rep,
    )

    # Validate all documents in read-only mode
    _emit("validate", 82, "开始质量门禁校验...", None)
    validate_rep = validate_docs(root, strict=True)
    v_count = validate_rep.get("violation_count", 0)
    v_msg = "质量校验完成：通过" if validate_rep.get("passed", True) else f"质量校验完成：发现 {v_count} 项问题"
    _emit("validate", 90, v_msg, validate_rep)

    # Index and export catalog.json
    _emit("index", 92, "开始更新检索索引与 CodeGraph...", None)
    index_rep = run_index(root, rebuild=False)
    _emit("index", 100, "索引与目录更新完成", index_rep)

    # Mark committed items done & advance processed_commit_sha if no failed items
    state = load_sync_state(root)
    proposed_set = set(meta_rep.get("proposed") or [])
    for sid, src_state in (state.get("sources") or {}).items():
        if source_id and sid != source_id:
            continue
        has_failed = False
        for item in (src_state.get("items") or {}).values():
            did = item.get("doc_id")
            if did in proposed_set:
                item["status"] = "pending_merge"
                item["updated_at"] = utc_now_iso()
            elif item.get("status") in ("pending", "committing") and did in set(meta_rep.get("updated") or []):
                item["status"] = "done"
                item["error"] = None
                item["updated_at"] = utc_now_iso()
            if item.get("status") == "failed":
                has_failed = True

        if not has_failed and src_state.get("fetched_commit_sha"):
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

    result: dict[str, Any] = {
        "sync": sync_rep,
        "ingest": ingest_rep,
        "normalize": norm_rep,
        "meta": meta_rep,
        "validate": validate_rep,
        "index": index_rep,
    }
    if extraction_rep is not None:
        result["extraction"] = extraction_rep

    if proposed_set:
        raise KBError(
            code="HUMAN_LOCK_CONFLICT",
            message=f"Pending human-lock merge conflicts for doc(s): {', '.join(sorted(proposed_set))}. Run 'kb-cli merge'.",
            exit_code=EXIT_MERGE_CONFLICT,
            details=result,
        )

    return result
