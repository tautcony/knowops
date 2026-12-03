"""Comprehensive tests for Phase 4 local Web UI, Enhancement Queue API, and YAML Config Center."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app as cli_app
from kb_cli.core.config import init_workspace
from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.pipeline import run_pipeline
from kb_cli.core.sources import add_source
from kb_cli.web.app import create_app
from kb_cli.web.enhance_store import append_job_event, enhance_job_dir, open_jobs_db


def _setup_workspace(tmp_path: Path) -> tuple[Path, str]:
    ws = tmp_path / "ws"
    init_workspace(ws)

    # Add enhancement profiles to kb-cli.yaml while keeping comments
    kb_yaml = ws / "kb-cli.yaml"
    kb_yaml.write_text(
        """# Workspace config comment
version: "1.1"
web:
  port: 8765
search:
  default_status: "published"
  include_needs_review: true # keep reviewable
llm:
  provider: "openai_compatible"
  base_url: "http://127.0.0.1:8000/v1"
  model: "gpt-4o-mini"
  api_key_env: "KB_LLM_API_KEY"
  timeout_sec: 60
enhancement:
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


def test_spa_serving_and_health_without_auth(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    app = create_app(ws)
    client = TestClient(app)

    # Health endpoint works without any auth header
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["workspace_root"] == str(ws.resolve())

    # Unknown API route returns 404 JSON
    resp_404 = client.get("/api/nonexistent")
    assert resp_404.status_code == 404

    # SPA routes serve index.html
    for spa_route in ("/", "/sources", "/catalog", "/quality", "/jobs", "/config"):
        r = client.get(spa_route)
        assert r.status_code == 200
        assert "<div id=\"app\">" in r.text


def test_cli_web_binds_loopback_and_reads_config_port(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    runner = CliRunner()
    with patch("uvicorn.run") as mock_run:
        res = runner.invoke(cli_app, ["--root", str(ws), "web"])
        assert res.exit_code == 0, res.output
        mock_run.assert_called_once()
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] == 8765

    with patch("uvicorn.run") as mock_run:
        res2 = runner.invoke(cli_app, ["--root", str(ws), "web", "--port", "9001"])
        assert res2.exit_code == 0, res2.output
        _, kwargs2 = mock_run.call_args
        assert kwargs2["host"] == "127.0.0.1"
        assert kwargs2["port"] == 9001


def test_docs_api_optimistic_lock_redaction_and_upload_security(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # Catalog & search
    cat_res = client.get("/api/catalog?llm_processing_state=not_processed")
    assert cat_res.status_code == 200
    assert cat_res.json()["total"] == 1
    assert cat_res.json()["docs"][0]["doc_id"] == doc_id

    search_res = client.get("/api/search?q=Approval")
    assert search_res.status_code == 200
    assert len(search_res.json()["hits"]) == 1

    # Get doc
    doc_res = client.get(f"/api/docs/{doc_id}")
    assert doc_res.status_code == 200
    rev = doc_res.json()["meta"]["governance"]["revision"]

    # Stale revision -> 409
    stale_put = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": rev + 99, "content": "# Updated\n"},
    )
    assert stale_put.status_code == 409

    # Secret leak -> 400
    leak_put = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": rev, "content": "# Leak\nAWS_KEY=AKIAIOSFODNN7EXAMPLE\n"},
    )
    assert leak_put.status_code == 400
    assert leak_put.json()["detail"]["code"] == "REDACTION_LEAK"

    # Valid PUT increments revision & preserves enhancement block
    valid_put = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": rev, "content": "# Expense Spec\n\nUpdated body.\n", "owner": "alice"},
    )
    assert valid_put.status_code == 200
    assert valid_put.json()["revision"] == rev + 1

    # Path traversal upload -> 400
    bad_upload = client.post(
        f"/api/docs/{doc_id}/upload",
        files={"file": ("../../etc/passwd", b"bad", "text/plain")},
    )
    assert bad_upload.status_code == 400
    assert bad_upload.json()["detail"]["code"] == "PATH_TRAVERSAL"

    # Valid upload succeeds
    good_upload = client.post(
        f"/api/docs/{doc_id}/upload",
        files={"file": ("expense_v2.md", b"# Expense Spec V2\n\nNew content.\n", "text/markdown")},
    )
    assert good_upload.status_code == 200
    assert good_upload.json()["ok"] is True


def test_enhancement_queue_idempotency_events_and_job_scoped_merge(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]

    # Profiles
    prof_res = client.get("/api/enhancement/profiles")
    assert prof_res.status_code == 200
    assert "project-knowledge" in prof_res.json()["profiles"]

    # Single doc with stale revision -> 409
    stale_sub = client.post(
        "/api/enhancement/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev + 5}], "profile_id": "project-knowledge"},
    )
    assert stale_sub.status_code == 409

    # Idempotent submission
    idem_key = "test-idem-001"
    body = {"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge", "mode": "submit"}
    sub1 = client.post("/api/enhancement/jobs", headers={"Idempotency-Key": idem_key}, json=body)
    assert sub1.status_code == 202
    job_id = sub1.json()["results"][0]["job_id"]
    assert sub1.json()["results"][0]["outcome"] == "queued"

    # Replay with same Idempotency-Key returns identical response
    sub2 = client.post("/api/enhancement/jobs", headers={"Idempotency-Key": idem_key}, json=body)
    assert sub2.status_code == 202
    assert sub2.json() == sub1.json()

    # Batch submission without idem key shows already_active + revision_conflict
    batch = client.post(
        "/api/enhancement/jobs",
        json={
            "docs": [
                {"doc_id": doc_id, "expected_revision": rev},
                {"doc_id": "missing-doc", "expected_revision": 1},
            ],
            "profile_id": "project-knowledge",
        },
    )
    assert batch.status_code == 202
    outcomes = {r["doc_id"]: r["outcome"] for r in batch.json()["results"]}
    assert outcomes[doc_id] == "already_active"
    assert outcomes["missing-doc"] == "not_found"

    # Incremental after_event cursor
    detail1 = client.get(f"/api/enhancement/jobs/{job_id}?after_event=0").json()
    assert len(detail1["events"]) == 1
    cursor = detail1["last_event_id"]

    # Simulate worker producing a pending_merge candidate + second event
    jdir = enhance_job_dir(ws, job_id)
    cand_path = jdir / "candidate.md"
    cand_path.write_text(
        doc["content"].rstrip() + "\n\n<!-- kb-cli:enhancement:start -->\n## Agent 知识提炼\n- Rule 1\n<!-- kb-cli:enhancement:end -->\n",
        encoding="utf-8",
    )
    conn = open_jobs_db(ws)
    try:
        conn.execute(
            "UPDATE enhancement_jobs SET status = 'pending_merge', phase = 'pending_merge', candidate_path = ?, heartbeat_at = ? WHERE job_id = ?",
            (str(cand_path), utc_now_iso(), job_id),
        )
        append_job_event(conn, job_id, phase="pending_merge", event_type="candidate_ready", message="Candidate ready for merge.")
        conn.commit()
    finally:
        conn.close()

    detail2 = client.get(f"/api/enhancement/jobs/{job_id}?after_event={cursor}").json()
    assert len(detail2["events"]) == 1
    assert detail2["events"][0]["event_type"] == "candidate_ready"

    # Merge via job_id
    merge_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": rev, "action": "accept_candidate", "job_id": job_id},
    )
    assert merge_res.status_code == 200
    assert merge_res.json()["revision"] == rev + 1

    # Verify job is succeeded and doc has enhancement block
    after_job = client.get(f"/api/enhancement/jobs/{job_id}").json()
    assert after_job["job"]["status"] == "succeeded"
    after_doc = client.get(f"/api/docs/{doc_id}").json()
    assert "<!-- kb-cli:enhancement:start -->" in after_doc["content"]
    assert after_doc["llm_processing_state"] == "current"


def test_config_center_optimistic_lock_cross_validation_and_comment_preservation(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # 1. Cross-file validation: taxonomy referencing nonexistent profile -> 400
    tax_get = client.get("/api/config/taxonomy").json()
    tax_rev = tax_get["config_revision"]
    bad_cats = json.loads(json.dumps(tax_get["data"]["categories"]))
    bad_cats["product_doc"]["scenarios"]["requirement_spec"]["enhancement_profile"] = "nonexistent-profile"
    val_bad = client.post(
        "/api/config/taxonomy/validate",
        json={"expected_config_revision": tax_rev, "patch": {"categories": bad_cats}},
    ).json()
    assert val_bad["valid"] is False
    assert any("nonexistent-profile" in e["message"] for e in val_bad["errors"])

    # 2. Valid taxonomy binding + comment preservation
    tax_path = ws / "rules" / "taxonomy.yaml"
    original_tax_text = tax_path.read_text(encoding="utf-8")
    assert "# " in original_tax_text  # taxonomy.yaml has top-level comment
    good_cats = json.loads(json.dumps(tax_get["data"]["categories"]))
    good_cats["product_doc"]["scenarios"]["requirement_spec"]["enhancement_profile"] = "project-knowledge"
    patch_tax = client.patch(
        "/api/config/taxonomy",
        json={"expected_config_revision": tax_rev, "patch": {"categories": good_cats}},
    )
    assert patch_tax.status_code == 200
    new_tax_text = tax_path.read_text(encoding="utf-8")
    assert "# " in new_tax_text
    assert "project-knowledge" in new_tax_text

    # 3. Workspace comment preservation & 409 optimistic lock conflict
    ws_get = client.get("/api/config/workspace").json()
    ws_rev = ws_get["config_revision"]

    patch_ws = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": ws_rev, "patch": {"web": {"port": 8899}}},
    )
    assert patch_ws.status_code == 200
    ws_text = (ws / "kb-cli.yaml").read_text(encoding="utf-8")
    assert "# Workspace config comment" in ws_text
    assert "# keep reviewable" in ws_text
    assert "8899" in ws_text

    # Stale revision -> 409 Conflict without overwriting disk
    conflict_ws = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": ws_rev, "patch": {"web": {"port": 7777}}},
    )
    assert conflict_ws.status_code == 409
    assert conflict_ws.json()["detail"]["code"] == "CONFIG_REVISION_CONFLICT"
    assert "7777" not in (ws / "kb-cli.yaml").read_text(encoding="utf-8")


def test_frontend_xss_sanitization_and_mermaid_strict_config() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    md_util = (repo_root / "web" / "src" / "utils" / "markdown.ts").read_text(encoding="utf-8")
    md_comp = (repo_root / "web" / "src" / "components" / "MarkdownPreview.vue").read_text(encoding="utf-8")
    assert "DOMPurify.sanitize" in md_util
    assert "'script'" in md_util
    assert "securityLevel: 'strict'" in md_comp
    assert (repo_root / "kb_cli" / "web" / "static" / "index.html").is_file()


def test_sources_list_and_sync_endpoint(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    res = client.get("/api/sources")
    assert res.status_code == 200
    body = res.json()
    assert len(body["sources"]) == 1
    src = body["sources"][0]
    assert src["id"] == "local-prod"
    assert src["source_id"] == "local-prod"
    assert src["type"] == "local_dir"
    assert src["source_type"] == "local_dir"
    assert src["done_count"] == 1

    sync_res = client.post("/api/sources/local-prod/sync")
    assert sync_res.status_code == 200
    assert sync_res.json()["ok"] is True


def test_web_submitted_job_claimed_by_worker_and_heartbeat_visible(tmp_path: Path) -> None:
    from kb_cli.core.enhance.queue import claim_next_job, upsert_worker_heartbeat

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))
    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]

    sub = client.post(
        "/api/enhancement/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    claimed = claim_next_job(ws, worker_id="worker-test-1")
    assert claimed is not None
    assert claimed["job_id"] == job_id

    upsert_worker_heartbeat(ws, "worker-test-1", status="idle")
    health = client.get("/api/health").json()
    assert health["worker_heartbeat"] is not None
    assert health["worker_heartbeat"]["worker_id"] == "worker-test-1"
    assert health["worker_heartbeat"]["last_heartbeat_at"]
