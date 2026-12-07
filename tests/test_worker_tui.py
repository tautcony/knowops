"""Tests for the extraction worker TUI supervisor, stable ID reuse, IP grouping, and remote worker API."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.config import init_workspace
from kb_cli.core.envelope import KBError
from kb_cli.core.extraction.queue import local_host_slug
from kb_cli.core.extraction.tui import WorkerPoolSupervisor
from kb_cli.core.extraction.worker import normalize_server_url
from kb_cli.web.app import create_app
from kb_cli.core.extraction.queue import open_jobs_db

runner = CliRunner()


def test_extract_worker_help_shows_tui_and_server_options() -> None:
    res = runner.invoke(app, ["extract", "worker", "--help"])
    assert res.exit_code == 0
    help_text = re.sub(r"\x1b\[[0-9;]*m", "", res.stdout)
    assert "--workers" in help_text
    assert "--tui" in help_text
    assert "--no-tui" in help_text
    assert "--server" in help_text


def test_normalize_server_url() -> None:
    assert normalize_server_url("192.168.1.10") == "http://192.168.1.10:8765"
    assert normalize_server_url("192.168.1.10:9000/") == "http://192.168.1.10:9000"
    assert normalize_server_url("https://kb.internal:8443") == "https://kb.internal:8443"


def test_worker_pool_supervisor_scales_reuses_ids_and_groups_by_ip(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    host_slug = local_host_slug()
    sup = WorkerPoolSupervisor(ws, poll_interval=0.2, lease_sec=30)
    try:
        assert sup.scale_to(2) == 2

        deadline = time.monotonic() + 8.0
        snap = sup.snapshot()
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 2 and all(w["state"] in ("idle", "active") for w in snap["workers"]):
                break
            time.sleep(0.15)

        assert snap["target"] == 2
        assert snap["running"] == 2
        worker_ids_first = sorted(w["worker_id"] for w in snap["workers"])
        assert worker_ids_first == [f"worker-{host_slug}-1", f"worker-{host_slug}-2"]

        client = TestClient(create_app(ws))
        workers_resp = client.get("/api/extraction/workers")
        assert workers_resp.status_code == 200
        wdata = workers_resp.json()
        assert wdata["summary"]["online_groups"] == 1
        assert wdata["summary"]["online_workers"] == 2
        assert wdata["groups"][0]["ip"] == "127.0.0.1"
        assert len(wdata["groups"][0]["workers"]) == 2

        deadline = time.monotonic() + 8.0
        while sup.scale_to(1) != 1:
            assert time.monotonic() < deadline
            time.sleep(0.15)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 1:
                break
            time.sleep(0.15)
        assert snap["running"] == 1
    finally:
        sup.stop_all(timeout=5.0)


    # Restarting a new supervisor on the same host reuses the stopped worker IDs.
    sup2 = WorkerPoolSupervisor(ws, poll_interval=0.2, lease_sec=30)
    try:
        assert sup2.scale_to(2) == 2
        deadline = time.monotonic() + 8.0
        snap2 = sup2.snapshot()
        while time.monotonic() < deadline:
            snap2 = sup2.snapshot()
            if snap2["running"] == 2 and all(w["state"] in ("idle", "active") for w in snap2["workers"]):
                break
            time.sleep(0.15)
        assert sorted(w["worker_id"] for w in snap2["workers"]) == [
            f"worker-{host_slug}-1",
            f"worker-{host_slug}-2",
        ]
    finally:
        sup2.stop_all(timeout=5.0)

    from sqlalchemy import select
    from kb_cli.core.models.jobs import WorkerHeartbeat

    conn = open_jobs_db(ws)
    try:
        rows = conn.execute(select(WorkerHeartbeat.worker_id, WorkerHeartbeat.status)).mappings().all()
        assert len(rows) == 2
        assert all(r["status"] == "stopped" for r in rows)
    finally:
        conn.close()


def test_remote_worker_rpc_heartbeat_and_empty_claim(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    client = TestClient(create_app(ws))

    hb = client.post(
        "/api/extraction/workers/heartbeat",
        json={
            "worker_id": "worker-gpu01-1",
            "status": "idle",
            "meta": {"ip": "10.0.0.21", "host": "gpu01", "group_type": "tui", "processed_count": 3},
        },
    )
    assert hb.status_code == 200
    assert hb.json()["ok"] is True

    claim = client.post("/api/extraction/workers/claim", json={"worker_id": "worker-gpu01-1", "lease_sec": 60})
    assert claim.status_code == 200
    assert claim.json()["job"] is None

    listing = client.get("/api/extraction/workers").json()
    assert listing["summary"]["online_groups"] == 1
    assert listing["groups"][0]["ip"] == "10.0.0.21"
    assert listing["groups"][0]["processed_count"] == 3


def test_remote_worker_reuses_workspace_for_separate_snapshots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise remote reference snapshots and candidate provenance across worker runs."""
    import httpx
    import yaml

    from kb_cli.core.extraction import worker
    from kb_cli.core.extraction.agent_adapter import AgentRunResult, build_extraction_prompt
    from kb_cli.core.extraction.queue import submit_job
    from kb_cli.core.pipeline.runner import run_pipeline

    ws = tmp_path / "ws"
    init_workspace(ws)
    src = tmp_path / "src"
    src.mkdir()
    primary_quote = "Rejected orders return PAY-4021."
    reference_quote = "PAY-4021 requires a retry after 30 seconds."
    (src / "alpha.md").write_text(f"# Alpha\n\n{primary_quote}\n", encoding="utf-8")
    (src / "retry.md").write_text(f"# Retry contract\n\n{reference_quote}\n", encoding="utf-8")

    cfg = yaml.safe_load((ws / "kb-cli.yaml").read_text(encoding="utf-8")) or {}
    cfg["extraction"] = {
        "max_concurrent_jobs": 1,
        "profiles": {
            "test-profile": {
                "agent": "pi",
                "model": "openai/gpt-4o-mini",
                "startup_prompt": "Extract knowledge.",
                "skills": ["extract-project-knowledge"],
                "timeout_sec": 30,
            }
        },
    }
    (ws / "kb-cli.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    registry = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "docs-src",
                "source_type": "local_dir",
                "path": str(src),
                "path_mappings": [{"glob": "**/*.md", "doc_type": "product_doc/tech_design"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(
        yaml.safe_dump(registry, allow_unicode=True), encoding="utf-8"
    )
    rep = run_pipeline(ws, source_id="docs-src")
    assert rep["ingest"]["processed"] == 2

    meta_paths: dict[str, Path] = {}
    for path in (ws / "kb" / "docs").glob("*/*/*/doc.meta.json"):
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta_paths[Path(meta["source"]["raw_path"]).name] = path
    primary_meta = meta_paths["alpha.md"]
    reference_id = meta_paths["retry.md"].parent.name
    client = TestClient(create_app(ws, start_builtin_worker=False))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    invocations: list[tuple[Path, Path]] = []
    reference_modes: list[str] = []

    def mock_agent(*, cwd: Path, snapshot_dir: Path, skill_files: list[Path], **kwargs) -> AgentRunResult:
        invocations.append((cwd, snapshot_dir))
        assert cwd.is_dir()
        assert kwargs["agent"] == "pi"
        assert skill_files == [snapshot_dir / ".agents" / "skills" / "extract-project-knowledge" / "SKILL.md"]
        assert skill_files[0].is_file()
        manifest = json.loads((snapshot_dir / "inputs" / "manifest.json").read_text(encoding="utf-8"))
        reference_modes.append(manifest["reference_mode"])
        primary, reference = manifest["inputs"]
        assert reference["role"] == "reference" and reference["doc_id"] == reference_id
        prompt = build_extraction_prompt(snapshot_dir, kwargs["prompt"])
        assert reference["file"] in prompt and "primary input and each listed reference together" in prompt
        evidences = []
        for entry, quote in ((primary, primary_quote), (reference, reference_quote)):
            lines = (snapshot_dir / entry["file"]).read_text(encoding="utf-8").splitlines()
            line_number = lines.index(quote) + 1
            evidences.append({
                "input_id": entry["input_id"], "start_line": line_number, "end_line": line_number, "quote": quote,
            })
        return AgentRunResult(
            candidate={
                "schema_version": "1.0",
                "items": [{
                    "kind": "fact",
                    "title": "Retry rejected orders",
                    "content": "Retry rejected orders returning PAY-4021 after 30 seconds.",
                    "evidences": evidences,
                }],
            },
            events=[],
            raw_stdout="",
        )

    monkeypatch.setattr(worker, "run_agent", mock_agent)
    for refs in (None, [reference_id]):
        job = submit_job(
            ws, doc_id=primary_meta.parent.name, profile_id="test-profile", ref_doc_ids=refs, rerun=bool(refs),
        )
        result = worker.run_remote_worker("http://testserver:8765", worker_id="remote-worker", once=True)
        assert result["processed_count"] == 1
        assert result["results"][0]["job_id"] == job["job_id"]
        assert result["results"][0]["status"] == "succeeded", result
        meta = json.loads(primary_meta.read_text(encoding="utf-8"))
        assert [ref["doc_id"] for ref in meta["extraction"]["last_applied"]["references"]] == [reference_id]

    assert reference_modes == ["auto", "explicit"]
    (first_cwd, first_snapshot), (second_cwd, second_snapshot) = invocations
    assert first_cwd == second_cwd
    assert first_cwd.name == "kb" and first_cwd.is_relative_to(cache)
    assert first_snapshot != second_snapshot
    assert not first_snapshot.exists() and not second_snapshot.exists()


def test_idle_worker_renews_heartbeat_between_polls(tmp_path: Path, monkeypatch) -> None:
    """An idle worker must keep its heartbeat fresh, otherwise dispatch treats it as offline."""
    from kb_cli.core.extraction import worker as worker_mod

    ws = tmp_path / "ws"
    init_workspace(ws)
    beats: list[str] = []
    monkeypatch.setattr(
        worker_mod, "upsert_worker_heartbeat", lambda *a, **k: beats.append(str(k.get("status")))
    )
    monkeypatch.setattr(worker_mod, "process_one_sync_chunk", lambda *a, **k: None)
    monkeypatch.setattr(worker_mod, "process_one_job", lambda *a, **k: None)

    real_sleep = time.sleep
    started = time.monotonic()

    def fake_sleep(_sec: float) -> None:
        if time.monotonic() - started > 0.25:
            raise KeyboardInterrupt
        real_sleep(0.01)

    monkeypatch.setattr(worker_mod.time, "sleep", fake_sleep)

    worker_mod.run_worker(ws, worker_id="worker-hb", poll_interval=0.05, heartbeat_interval_sec=0.05)

    assert beats.count("idle") >= 3, beats


def test_scale_down_never_kills_active_workers(tmp_path: Path) -> None:
    from kb_cli.core.extraction.queue import upsert_worker_heartbeat

    ws = tmp_path / "ws"
    init_workspace(ws)
    sup = WorkerPoolSupervisor(ws, poll_interval=0.2, lease_sec=30)
    try:
        assert sup.scale_to(3) == 3
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 3:
                break
            time.sleep(0.15)

        wids = sorted(w["worker_id"] for w in sup.snapshot()["workers"])
        assert len(wids) == 3
        # Mark first 2 workers as active with running job IDs; leave 3rd idle.
        upsert_worker_heartbeat(ws, wids[0], status="active", active_job_id="enh_test_1")
        upsert_worker_heartbeat(ws, wids[1], status="active", active_job_id="enh_test_2")

        # Request scale down to 1: should stop only the 1 idle worker and stop at 2.
        actual = sup.scale_to(1)
        assert actual == 2
        assert sup.target_count == 2

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 2:
                break
            time.sleep(0.15)
        remaining = sorted(w["worker_id"] for w in sup.snapshot()["workers"])
        assert remaining == wids[:2]
    finally:
        sup.stop_all(timeout=5.0)



def test_chunked_parallel_sync_with_workers_and_config_chunk_size(tmp_path: Path) -> None:
    import yaml

    from kb_cli.core.pipeline.runner import run_pipeline

    ws = tmp_path / "ws"
    init_workspace(ws)
    src = tmp_path / "src"
    src.mkdir()
    for i in range(5):
        (src / f"doc_{i}.md").write_text(f"# Doc {i}\n\nContent for document {i}.\n", encoding="utf-8")

    cfg = yaml.safe_load((ws / "kb-cli.yaml").read_text(encoding="utf-8")) or {}
    cfg["pipeline"] = {"chunk_size": 2}
    (ws / "kb-cli.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    registry = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "docs-src",
                "source_type": "local_dir",
                "path": str(src),
                "path_mappings": [{"glob": "**/*.md", "doc_type": "product_doc/tech_design"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(
        yaml.safe_dump(registry, allow_unicode=True), encoding="utf-8"
    )

    sup = WorkerPoolSupervisor(ws, poll_interval=0.15, lease_sec=30)
    try:
        sup.scale_to(2)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 2 and all(w["state"] == "idle" for w in snap["workers"]):
                break
            time.sleep(0.1)

        stages: list[str] = []
        rep = run_pipeline(
            ws,
            source_id="docs-src",
            on_stage=lambda st, _pct, msg, _detail: stages.append(f"{st}:{msg}"),
        )
        assert rep["ingest"]["processed"] == 5
        assert len(rep["meta"]["updated"]) == 5
        assert any("分块" in s for s in stages)

        from sqlalchemy import select
        from kb_cli.core.models.jobs import SyncChunkJob

        conn = open_jobs_db(ws)
        try:
            chunks = conn.execute(select(SyncChunkJob.chunk_id, SyncChunkJob.status)).mappings().all()
            assert len(chunks) == 4
            assert all(c["status"] == "succeeded" for c in chunks)
            assert sum(1 for c in chunks if c["chunk_id"].startswith("syncchk_")) == 3
            assert sum(1 for c in chunks if c["chunk_id"].startswith("syncidx_")) == 1
        finally:
            conn.close()
    finally:
        sup.stop_all(timeout=5.0)


def test_chunk_dispatch_times_out_when_no_progress(tmp_path: Path, monkeypatch) -> None:
    """A dispatched chunk that never finishes must not hang the pipeline forever."""
    import yaml

    from kb_cli.core.pipeline import runner as runner_mod

    ws = tmp_path / "ws"
    init_workspace(ws)
    src = tmp_path / "src"
    src.mkdir()
    for i in range(3):
        (src / f"doc_{i}.md").write_text(f"# Doc {i}\n\nBody {i}\n", encoding="utf-8")

    cfg = yaml.safe_load((ws / "kb-cli.yaml").read_text(encoding="utf-8")) or {}
    cfg["pipeline"] = {"chunk_size": 1, "chunk_timeout_sec": 0.5}
    (ws / "kb-cli.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    registry = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "docs-src",
                "source_type": "local_dir",
                "path": str(src),
                "path_mappings": [{"glob": "**/*.md", "doc_type": "product_doc/tech_design"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(
        yaml.safe_dump(registry, allow_unicode=True), encoding="utf-8"
    )

    monkeypatch.setattr(runner_mod, "has_online_local_workers", lambda *a, **k: True)
    monkeypatch.setattr(
        runner_mod,
        "get_sync_chunks_status",
        lambda *a, **k: [{"chunk_index": 0, "status": "running", "result": {}}],
    )

    with pytest.raises(KBError) as excinfo:
        runner_mod.run_pipeline(ws, source_id="docs-src")
    assert excinfo.value.code == "SYNC_CHUNK_TIMEOUT"
    from kb_cli.core.pipeline.sources import load_sync_state

    assert load_sync_state(ws)["sources"]["docs-src"].get("last_error")


def test_web_sync_job_dispatches_to_workers_without_lock_deadlock(tmp_path: Path) -> None:
    import yaml

    from kb_cli.web.sync_jobs import create_sync_job, run_sync_job_sync

    ws = tmp_path / "ws"
    init_workspace(ws)
    src = tmp_path / "src"
    src.mkdir()
    for i in range(3):
        (src / f"note_{i}.md").write_text(f"# Note {i}\n\nBody {i}\n", encoding="utf-8")

    registry = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "notes-src",
                "source_type": "local_dir",
                "path": str(src),
                "path_mappings": [{"glob": "**/*.md", "doc_type": "product_doc/tech_design"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(
        yaml.safe_dump(registry, allow_unicode=True), encoding="utf-8"
    )

    sup = WorkerPoolSupervisor(ws, poll_interval=0.15, lease_sec=30)
    try:
        sup.scale_to(2)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 2 and all(w["state"] == "idle" for w in snap["workers"]):
                break
            time.sleep(0.1)

        job = create_sync_job(ws, source_id="notes-src", full=False)
        res = run_sync_job_sync(ws, job_id=job["job_id"], source_id="notes-src", full=False)
        assert res["ok"] is True
        assert res["ingest"]["processed"] == 3

        from sqlalchemy import select
        from kb_cli.core.models.jobs import SyncChunkJob

        conn = open_jobs_db(ws)
        try:
            chunks = conn.execute(select(SyncChunkJob.chunk_id, SyncChunkJob.status)).mappings().all()
            assert len(chunks) == 2
            assert all(c["status"] == "succeeded" for c in chunks)
            assert any(c["chunk_id"].startswith("syncchk_") for c in chunks)
            assert any(c["chunk_id"].startswith("syncidx_") for c in chunks)
        finally:
            conn.close()
    finally:
        sup.stop_all(timeout=5.0)


def test_extract_json_from_text_handles_prose_prefixed_raw_json() -> None:
    from kb_cli.core.extraction.agent_adapter import extract_json_from_text

    text = (
        "我会按快照清单读取主输入并运行校验脚本，标签格式例如 {\"tag\": \"role:dev\"}。"
        '{\n  "schema_version": "1.0",\n  "suggested_tags": [],\n  "items": [{"kind": "fact", "title": "T", "content": "C", "evidences": []}]\n}'
    )
    cand = extract_json_from_text(text)
    assert cand is not None
    assert cand["schema_version"] == "1.0"
    assert len(cand["items"]) == 1


def test_worker_groups_snapshot_includes_sync_chunks(tmp_path: Path) -> None:
    from kb_cli.core.doc_utils import utc_now_iso
    from kb_cli.core.extraction.queue import get_worker_groups_snapshot, upsert_worker_heartbeat
    from kb_cli.core.models.jobs import SyncChunkJob

    ws = tmp_path / "ws"
    init_workspace(ws)
    now = utc_now_iso()
    conn = open_jobs_db(ws)
    try:
        conn.add_all(
            [
                SyncChunkJob(
                    chunk_id="syncchk_run1",
                    sync_job_id="sync_1",
                    source_id="src1",
                    chunk_index=15,
                    total_chunks=45,
                    source_keys_json="[]",
                    status="running",
                    worker_id="w-1",
                    created_at=now,
                    started_at=now,
                ),
                SyncChunkJob(
                    chunk_id="syncchk_q1",
                    sync_job_id="sync_1",
                    source_id="src1",
                    chunk_index=16,
                    total_chunks=45,
                    source_keys_json="[]",
                    status="queued",
                    created_at=now,
                ),
                SyncChunkJob(
                    chunk_id="syncchk_ok1",
                    sync_job_id="sync_1",
                    source_id="src1",
                    chunk_index=1,
                    total_chunks=45,
                    source_keys_json="[]",
                    status="succeeded",
                    created_at=now,
                    finished_at=now,
                ),
            ]
        )
        conn.commit()
    finally:
        conn.close()

    upsert_worker_heartbeat(ws, "w-1", status="active", active_job_id="syncchk_run1", meta={"pid": 12345, "ip": "10.0.0.2"})

    conn = open_jobs_db(ws)
    try:
        snap = get_worker_groups_snapshot(conn)
    finally:
        conn.close()

    assert snap["summary"]["queue"] == {
        "queued": 1,
        "running": 1,
        "pending_merge": 0,
        "succeeded": 1,
        "failed": 0,
    }
    workers = [w for g in snap["groups"] for w in g["workers"]]
    w1 = next(w for w in workers if w["worker_id"] == "w-1")
    assert w1["active_job_id"] == "syncchk_run1"
    assert w1["active_phase"] == "sync 15/45"
    assert w1["active_doc_id"] is None


def test_worker_graceful_drain_finishes_current_job_without_claiming_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from kb_cli.core.extraction import worker as worker_mod

    ws = tmp_path / "ws"
    init_workspace(ws)
    stop_ev = threading.Event()
    claimed: list[int] = []
    first_started = threading.Event()

    def _fake_sync_chunk(root: Path, *, worker_id: str, lease_sec: int = 300, log_fn=None):
        idx = len(claimed) + 1
        claimed.append(idx)
        if idx == 1:
            first_started.set()
            # Simulate drain arriving mid-task: worker must finish this task and not claim idx=2.
            time.sleep(0.15)
            return {"job_id": f"syncchk_{idx}", "status": "succeeded"}
        return {"job_id": f"syncchk_{idx}", "status": "succeeded"}

    monkeypatch.setattr(worker_mod, "process_one_sync_chunk", _fake_sync_chunk)
    monkeypatch.setattr(worker_mod, "process_one_job", lambda *a, **kw: None)

    result_box: dict[str, object] = {}

    def _runner() -> None:
        result_box["res"] = worker_mod.run_worker(
            ws,
            worker_id="w-drain",
            poll_interval=0.05,
            stop_event=stop_ev,
        )

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    assert first_started.wait(timeout=3.0)
    stop_ev.set()
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert claimed == [1]
    assert result_box["res"]["processed_count"] == 1


def test_supervisor_drain_all_and_force_stop(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    sup = WorkerPoolSupervisor(ws, poll_interval=0.2, lease_sec=30)
    try:
        assert sup.scale_to(1) == 1
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 1 and snap["workers"][0]["state"] in ("idle", "active"):
                break
            time.sleep(0.1)

        alive = sup.drain_all()
        assert alive == 1
        assert sup.target_count == 0
        # Wait for the idle worker to exit gracefully on SIGUSR1 / drain signal.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = sup.snapshot()
            if snap["running"] == 0:
                break
            time.sleep(0.1)
        assert sup.snapshot()["running"] == 0
    finally:
        sup.stop_all(timeout=2.0)


def test_tui_selection_scroll_and_log_filtering() -> None:
    from kb_cli.core.extraction.tui import (
        _compute_list_window,
        _move_worker_selection,
        _select_logs_for_view,
    )

    workers = [{"worker_id": f"w-{i}"} for i in range(1, 21)]
    assert _move_worker_selection(workers, None, 1) == "w-1"
    assert _move_worker_selection(workers, None, -1) == "w-20"
    assert _move_worker_selection(workers, "w-1", -1) == "w-1"
    assert _move_worker_selection(workers, "w-1", 1) == "w-2"
    assert _move_worker_selection(workers, "w-20", 1) == "w-20"

    assert _compute_list_window(20, 0, 0, 10) == (0, 10)
    assert _compute_list_window(20, 12, 0, 10) == (3, 13)
    assert _compute_list_window(20, 2, 5, 10) == (2, 12)

    snap = {
        "logs": ["10:00:00 [w-1] a", "10:00:01 [w-2] b"],
        "worker_logs": {
            "w-1": ["10:00:00 [w-1] a"],
            "w-2": ["10:00:01 [w-2] b"],
        },
    }
    assert _select_logs_for_view(snap, None) == ["10:00:00 [w-1] a", "10:00:01 [w-2] b"]
    assert _select_logs_for_view(snap, "w-2") == ["10:00:01 [w-2] b"]
    assert _select_logs_for_view(snap, None) == ["10:00:00 [w-1] a", "10:00:01 [w-2] b"]




