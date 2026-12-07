"""Tests for Web sources, Git/upload sync, sync job recovery, and built-in sync worker."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app as cli_app
from kb_cli.core.config import init_workspace
from kb_cli.core.extraction.queue import open_jobs_db
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.web.app import create_app


def _setup_workspace(tmp_path: Path) -> tuple[Path, str]:
    ws = tmp_path / "ws"
    init_workspace(ws)

    # Add extraction profiles to kb-cli.yaml while keeping comments
    kb_yaml = ws / "kb-cli.yaml"
    kb_yaml.write_text(
        """# Workspace config comment
version: "1.1"
web:
  port: 8765
search:
  default_status: "published"
  include_needs_review: true # keep reviewable
extraction:
  max_concurrent_jobs: 1
  profiles:
    project-knowledge:
      agent: pi
      model: "openai/gpt-4o-mini"
      startup_prompt: |
        Extract business rules.
      skills:
        - extract-project-knowledge
      timeout_sec: 1800
      max_attempts: 3
""",
        encoding="utf-8",
    )

    # Create a local_dir source with one markdown doc
    src_dir = tmp_path / "local_docs"
    src_dir.mkdir()
    (src_dir / "expense_spec.md").write_text(
        "# Expense Spec\n\n## Approval Rules\nExpenses above 5000 require VP approval.\n",
        encoding="utf-8",
    )
    add_source(
        ws,
        source_id="local-prod",
        source_type="local_dir",
        path=str(src_dir),
        category="product_doc",
        scenario="requirement_spec",
    )
    run_pipeline(ws, source_id="local-prod")

    # Find generated doc_id
    meta_files = list((ws / "kb" / "docs").glob("*/*/*/doc.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    return ws, meta["doc_id"]



def test_sources_list_and_sync_endpoint(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    res = client.get("/api/sources")
    assert res.status_code == 200
    body = res.json()
    assert len(body["sources"]) == 1
    src = body["sources"][0]
    assert "id" not in src
    assert src["source_id"] == "local-prod"
    assert "type" not in src
    assert src["source_type"] == "local_dir"
    assert src["done_count"] == 1

    sync_res = client.post("/api/sources/local-prod/sync")
    assert sync_res.status_code == 200
    assert sync_res.json()["ok"] is True
    assert sync_res.json().get("job_id")

    # Background sync job queue & stage event logs
    enqueue_res = client.post("/api/sources/local-prod/sync/jobs?full=true")
    assert enqueue_res.status_code == 202
    job_id = enqueue_res.json()["job"]["job_id"]

    jobs_res = client.get("/api/sources/sync/jobs")
    assert jobs_res.status_code == 200
    assert any(j["job_id"] == job_id for j in jobs_res.json()["jobs"])

    import time
    for _ in range(40):
        detail_res = client.get(f"/api/sources/sync/jobs/{job_id}")
        assert detail_res.status_code == 200
        job_detail = detail_res.json()["job"]
        if job_detail["status"] in ("succeeded", "failed"):
            break
        time.sleep(0.05)
    assert job_detail["status"] == "succeeded"
    assert job_detail["progress"] == 100
    stages = [ev["stage"] for ev in job_detail["events"]]
    assert "sync" in stages and "index" in stages and "done" in stages



def test_git_sync_ref_isolation_and_full_deletion_tracking(tmp_path: Path) -> None:
    import subprocess
    from kb_cli.core.pipeline.sources import load_sync_state
    from kb_cli.core.pipeline.sync import sync_sources

    repo = tmp_path / "upstream"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
    (repo / "a.md").write_text("# A\n", encoding="utf-8")
    (repo / "b.md").write_text("# B\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "tag", "v1.0"], cwd=repo, check=True, capture_output=True)

    ws = tmp_path / "ws"

    runner = CliRunner()
    assert runner.invoke(cli_app, ["init", "--dir", str(ws)]).exit_code == 0
    assert runner.invoke(
        cli_app,
        ["source", "add", "--id", "git-src", "--type", "git", "--url", str(repo), "--branch", "main", "--category", "product_doc", "--scenario", "tech_design", "--root", str(ws)],
    ).exit_code == 0

    sync_sources(ws, source_id="git-src")
    before_files = dict(load_sync_state(ws)["sources"]["git-src"]["files"])
    assert len(before_files) == 2

    # --ref snapshot must not mutate default branch files
    sync_sources(ws, source_id="git-src", ref="v1.0")
    after_ref_files = load_sync_state(ws)["sources"]["git-src"]["files"]
    assert after_ref_files == before_files

    # Delete b.md upstream and run --full; b.md must be marked deleted
    (repo / "b.md").unlink()
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "del b"], cwd=repo, check=True, capture_output=True)
    res_full = sync_sources(ws, source_id="git-src", full=True)
    assert res_full["sources"][0]["deprecated"] >= 0
    full_files = load_sync_state(ws)["sources"]["git-src"]["files"]
    b_item = next(v for v in full_files.values() if v.get("rel_path") == "b.md")
    assert b_item["status"] == "deleted"



def test_upload_source_type_sync_and_file_upload(tmp_path: Path) -> None:
    from kb_cli.core.pipeline.sources import add_source, list_sources
    from kb_cli.core.pipeline.sync import sync_sources

    ws, _ = _setup_workspace(tmp_path)
    added = add_source(ws, source_id="manual-uploads", source_type="upload")
    assert added["source_type"] == "upload"
    assert added["path"] == "kb/sources/files/manual-uploads"
    assert (ws / "kb/sources/files/manual-uploads").is_dir()

    # Syncing an empty upload source succeeds
    empty_sync = sync_sources(ws, source_id="manual-uploads")
    assert empty_sync["sources"][0]["source_id"] == "manual-uploads"

    client = TestClient(create_app(ws))

    # Reject path traversal on upload endpoint
    bad_upload = client.post(
        "/api/sources/manual-uploads/upload",
        files={"file": ("../evil.md", b"# Evil", "text/markdown")},
    )
    assert bad_upload.status_code == 400
    assert bad_upload.json()["detail"]["code"] == "PATH_TRAVERSAL"

    # Valid upload writes into upload dir and runs pipeline
    good_upload = client.post(
        "/api/sources/manual-uploads/upload",
        files={"file": ("uploaded_guide.md", b"# Uploaded Guide\n\nHello upload.", "text/markdown")},
    )
    assert good_upload.status_code == 200
    payload = good_upload.json()
    assert payload["ok"] is True
    assert payload["filename"] == "uploaded_guide.md"
    assert (ws / "kb/sources/files/manual-uploads/uploaded_guide.md").is_file()

    listed = list_sources(ws)
    upload_entry = next(s for s in listed if s["source_id"] == "manual-uploads")
    assert upload_entry["source_type"] == "upload"
    assert upload_entry["path"] == "kb/sources/files/manual-uploads"



def test_local_git_repo_source_sync_and_config_validation(tmp_path: Path) -> None:
    import subprocess
    from kb_cli.core.pipeline.sources import add_source, list_sources
    from kb_cli.core.pipeline.sync import sync_sources

    ws, _ = _setup_workspace(tmp_path)
    local_repo = tmp_path / "local_git_repo"
    local_repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(local_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(local_repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(local_repo), check=True)
    (local_repo / "docs").mkdir()
    (local_repo / "docs" / "arch.md").write_text("# Local Git Arch\n\nContent here.\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(local_repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(local_repo), check=True, capture_output=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(local_repo), text=True).strip()

    added = add_source(
        ws,
        source_id="local-code-repo",
        source_type="git",
        path=str(local_repo),
        branch="",
        category="product_doc",
        scenario="requirement_spec",
        glob="**/*.md",
    )
    assert added["path"] == str(local_repo)
    assert "url" not in added

    rep = sync_sources(ws, source_id="local-code-repo")
    assert rep["total_queued"] == 1
    assert rep["sources"][0]["fetched_commit_sha"] == head_sha
    assert not (ws / "kb" / "sources" / "git" / "local-code-repo").exists()

    listed = list_sources(ws)
    entry = next(s for s in listed if s["source_id"] == "local-code-repo")
    assert entry["path"] == str(local_repo)

    client = TestClient(create_app(ws))
    val_ok = client.post(
        "/api/config/sources/validate",
        json={
            "patch": {
                "sources": [
                    {
                        "source_id": "local-git",
                        "source_type": "git",
                        "path": str(local_repo),
                        "path_mappings": [],
                    },
                    {
                        "source_id": "uploads",
                        "source_type": "upload",
                        "path": "kb/sources/files/uploads",
                        "path_mappings": [],
                    },
                ]
            }
        },
    )
    assert val_ok.status_code == 200
    assert val_ok.json()["valid"] is True

    val_bad = client.post(
        "/api/config/sources/validate",
        json={
            "patch": {
                "sources": [
                    {
                        "source_id": "missing-git-loc",
                        "source_type": "git",
                        "path_mappings": [],
                    }
                ]
            }
        },
    )
    assert val_bad.status_code == 200
    assert val_bad.json()["valid"] is False
    assert any("url" in e["field"] for e in val_bad.json()["errors"])



def test_sync_job_recovers_after_restart_and_counts_source_scoped_partial_results(tmp_path: Path) -> None:
    from time import monotonic, sleep

    from kb_cli.core.pipeline.sync import sync_sources
    from kb_cli.web.sync_jobs import create_sync_job

    ws, _ = _setup_workspace(tmp_path)
    other = tmp_path / "unrelated"
    other.mkdir()
    (other / "other.md").write_text("# Unrelated\n\nother_pending\n", encoding="utf-8")
    add_source(ws, source_id="other", source_type="local_dir", path=str(other), category="product_doc", scenario="tech_design")
    sync_sources(ws, source_id="other")

    raw = tmp_path / "local_docs"
    (raw / "next.md").write_text("# Next\n\nnew_success\n", encoding="utf-8")
    (raw / "broken.docx").write_bytes(b"invalid office package")
    (raw / "unsupported.bin").write_bytes(b"unsupported")
    job = create_sync_job(ws, source_id="local-prod")
    # Represent the state left in SQLite by a process that stopped mid-run.
    from sqlalchemy import update as sa_update
    from kb_cli.core.models.jobs import SyncJob

    conn = open_jobs_db(ws)
    try:
        conn.execute(sa_update(SyncJob).where(SyncJob.job_id == job["job_id"]).values(status="running"))
        conn.commit()
    finally:
        conn.close()

    with TestClient(create_app(ws)) as client:
        deadline = monotonic() + 5
        while True:
            stored = client.get(f"/api/sources/sync/jobs/{job['job_id']}").json()["job"]
            if stored["status"] not in ("queued", "running"):
                break
            assert monotonic() < deadline
            sleep(0.02)
        assert stored["status"] == "partial"
        assert any("恢复" in event["message"] for event in stored["events"])
        assert stored["counts"]["processed_count"] == 2
        assert stored["counts"]["succeeded_count"] == 1
        assert stored["counts"]["failed_count"] == 1
        assert stored["counts"]["unsupported_count"] == 1
        assert stored["result"]["ingest"]["failed"][0]["path"] == "broken.docx"
        assert client.get("/api/search", params={"q": "new_success"}).json()["hits"]
        assert not client.get("/api/search", params={"q": "other_pending"}).json()["hits"]
        assert not list((ws / ".kb-cli").glob("sync-stage-*"))

        (raw / "broken.docx").unlink()
        retry = client.post("/api/sources/local-prod/sync").json()
        assert retry["ok"]
        assert retry["meta"]["updated"] == []
        assert retry["ingest"]["failed"] == []



def test_legacy_sync_jobs_json_migration_to_sqlite(tmp_path: Path) -> None:
    from kb_cli.core.pipeline.sync_queue import get_sync_job, import_legacy_sync_jobs, list_sync_jobs

    ws, _ = _setup_workspace(tmp_path)
    legacy_path = ws / "kb" / "sources" / "sync-jobs.json"
    lock_dir = ws / ".kb-cli" / "sync-jobs"
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / "dummy.lock").write_text("x", encoding="utf-8")
    legacy_path.write_text(
        json.dumps(
            [
                {
                    "job_id": "sync_done_1",
                    "source_id": "s1",
                    "full": False,
                    "status": "succeeded",
                    "progress": 100,
                    "current_stage": "done",
                    "created_at": "2026-01-01T00:00:00Z",
                    "events": [{"seq": 1, "stage": "done", "progress": 100, "message": "ok", "created_at": "2026-01-01T00:00:00Z"}],
                    "result": {"ok": True},
                },
                {
                    "job_id": "sync_stale_run",
                    "source_id": "s1",
                    "full": True,
                    "status": "running",
                    "progress": 40,
                    "current_stage": "ingest",
                    "created_at": "2026-01-02T00:00:00Z",
                    "events": [{"seq": 1, "stage": "ingest", "progress": 40, "message": "ingesting", "created_at": "2026-01-02T00:00:00Z"}],
                },
            ]
        ),
        encoding="utf-8",
    )

    imported = import_legacy_sync_jobs(ws)
    assert imported == 2
    assert not legacy_path.exists()
    assert not lock_dir.exists()

    done_job = get_sync_job(ws, "sync_done_1")
    assert done_job is not None and done_job["status"] == "succeeded"
    assert len(done_job["events"]) == 1

    failed_job = get_sync_job(ws, "sync_stale_run")
    assert failed_job is not None and failed_job["status"] == "failed"
    assert failed_job["error"]
    assert len(failed_job["events"]) == 2

    items, total = list_sync_jobs(ws)
    assert total == 2
    assert {i["job_id"] for i in items} == {"sync_done_1", "sync_stale_run"}



def test_web_builtin_worker_handles_sync_chunks_and_shuts_down(tmp_path: Path) -> None:
    from time import monotonic, sleep

    from sqlalchemy import select
    from kb_cli.core.models.jobs import SyncChunkJob

    ws, _ = _setup_workspace(tmp_path)
    raw = tmp_path / "local_docs"
    (raw / "via_worker.md").write_text("# Worker Sync\n\nbuiltin_worker_token\n", encoding="utf-8")

    with TestClient(create_app(ws)) as client:
        health = client.get("/api/health").json()
        assert health["worker_summary"]["total"] >= 1
        workers = health["worker_summary"]["workers"]
        builtin = next((w for w in workers if str(w["worker_id"]).startswith("worker-web-")), None)
        assert builtin is not None
        assert builtin["status"] in ("idle", "active")

        enqueue_res = client.post("/api/sources/local-prod/sync/jobs")
        assert enqueue_res.status_code == 202
        job_id = enqueue_res.json()["job"]["job_id"]

        deadline = monotonic() + 10.0
        while True:
            detail = client.get(f"/api/sources/sync/jobs/{job_id}").json()["job"]
            if detail["status"] not in ("queued", "running"):
                break
            assert monotonic() < deadline
            sleep(0.05)

        assert detail["status"] == "succeeded"
        assert any("Worker" in ev["message"] for ev in detail["events"])
        assert client.get("/api/search", params={"q": "builtin_worker_token"}).json()["hits"]

        conn = open_jobs_db(ws)
        try:
            chunks = conn.execute(select(SyncChunkJob)).scalars().all()
        finally:
            conn.close()
        assert len(chunks) >= 1
        assert all(c.status == "succeeded" for c in chunks)
        assert any(str(c.worker_id).startswith("worker-web-") for c in chunks)

    health_after = TestClient(create_app(ws, start_builtin_worker=False)).get("/api/health").json()
    assert health_after["worker_summary"]["total"] == 0



def test_web_builtin_worker_preserves_kb_error_on_sync_chunk_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from time import monotonic, sleep
    import kb_cli.core.pipeline.runner as runner_mod
    from kb_cli.core.envelope import KBError

    ws, _ = _setup_workspace(tmp_path)
    raw = tmp_path / "local_docs"
    (raw / "fail_chunk.md").write_text("# Fail Chunk\n\nboom\n", encoding="utf-8")

    def _fail_batch(*args, **kwargs):
        raise KBError(code="VALIDATION_FAILED", message="Validation failed with 3 violation(s).", exit_code=2)

    monkeypatch.setattr(runner_mod, "process_sync_chunk", _fail_batch)

    with TestClient(create_app(ws)) as client:
        enqueue_res = client.post("/api/sources/local-prod/sync/jobs")
        assert enqueue_res.status_code == 202
        job_id = enqueue_res.json()["job"]["job_id"]

        deadline = monotonic() + 10.0
        while True:
            detail = client.get(f"/api/sources/sync/jobs/{job_id}").json()["job"]
            if detail["status"] not in ("queued", "running"):
                break
            assert monotonic() < deadline
            sleep(0.05)

        assert detail["status"] == "failed"
        assert "Validation failed with 3 violation(s)." in (detail["error"] or "")
        assert (detail.get("result") or {}).get("error_code") == "VALIDATION_FAILED"

