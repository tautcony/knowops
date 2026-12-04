"""Tests for the extraction worker TUI supervisor, stable ID reuse, IP grouping, and remote worker API."""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.config import init_workspace
from kb_cli.core.extraction.queue import local_host_slug
from kb_cli.core.extraction.tui import WorkerPoolSupervisor
from kb_cli.core.extraction.worker import normalize_server_url
from kb_cli.web.app import create_app
from kb_cli.web.extraction_store import open_jobs_db

runner = CliRunner()


def test_extract_worker_help_shows_tui_and_server_options() -> None:
    res = runner.invoke(app, ["extract", "worker", "--help"])
    assert res.exit_code == 0
    assert "--workers" in res.stdout
    assert "--tui" in res.stdout
    assert "--no-tui" in res.stdout
    assert "--server" in res.stdout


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

        assert sup.scale_to(1) == 1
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

    conn = open_jobs_db(ws)
    try:
        rows = conn.execute("SELECT worker_id, status FROM worker_heartbeats").fetchall()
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

        conn = open_jobs_db(ws)
        try:
            chunks = conn.execute("SELECT status FROM sync_chunk_jobs").fetchall()
            assert len(chunks) == 3
            assert all(c["status"] == "succeeded" for c in chunks)
        finally:
            conn.close()
    finally:
        sup.stop_all(timeout=5.0)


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

        conn = open_jobs_db(ws)
        try:
            chunks = conn.execute("SELECT status FROM sync_chunk_jobs").fetchall()
            assert len(chunks) == 1
            assert chunks[0]["status"] == "succeeded"
        finally:
            conn.close()
    finally:
        sup.stop_all(timeout=5.0)

