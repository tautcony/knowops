"""Comprehensive tests for Phase 4 local Web UI, Extraction Queue API, and YAML Config Center."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app as cli_app
from kb_cli.core.config import init_workspace
from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.web.app import create_app
from kb_cli.core.extraction.queue import append_job_event, extraction_job_dir, open_jobs_db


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


def test_doc_update_noop_preserves_files_revision_and_index(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))
    path = f"/api/docs/{doc_id}"
    meta_path = next((ws / "kb" / "docs").glob(f"*/*/{doc_id}/doc.meta.json"))
    md_path = meta_path.with_name("doc.md")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.pop("curated", None)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def generation_id() -> int:
        with sqlite3.connect(ws / "kb" / "index" / "index.sqlite") as conn:
            return int(conn.execute("SELECT value FROM index_meta WHERE key='generation_id'").fetchone()[0])

    detail = client.get(path).json()
    revision = detail["meta"].get("governance", {}).get("revision", 1)
    original_meta = meta_path.read_bytes()
    original_md = md_path.read_bytes()
    original_generation = generation_id()
    noop = client.put(path, json={"expected_revision": revision, "content": detail["content"]})
    assert noop.status_code == 200, noop.text
    assert noop.json()["changed"] is False
    assert noop.json()["revision"] == revision
    assert meta_path.read_bytes() == original_meta
    assert md_path.read_bytes() == original_md
    assert generation_id() == original_generation
    assert "curated" not in json.loads(meta_path.read_text(encoding="utf-8"))

    # Old metadata without governance also stays byte-identical on an exact save.
    legacy_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    legacy_meta.pop("governance", None)
    meta_path.write_text(json.dumps(legacy_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    legacy_bytes = meta_path.read_bytes()
    legacy_generation = generation_id()
    legacy_noop = client.put(path, json={"expected_revision": 1, "content": detail["content"]})
    assert legacy_noop.status_code == 200, legacy_noop.text
    assert legacy_noop.json()["changed"] is False
    assert legacy_noop.json()["revision"] == 1
    assert meta_path.read_bytes() == legacy_bytes
    assert md_path.read_bytes() == original_md
    assert generation_id() == legacy_generation

    metadata_edit = client.put(path, json={"expected_revision": 1, "title": "Expense Spec Updated"})
    assert metadata_edit.status_code == 200 and metadata_edit.json()["changed"] is True
    assert metadata_edit.json()["revision"] == 2
    status_edit = client.put(path, json={"expected_revision": 2, "status": "published"})
    assert status_edit.status_code == 200 and status_edit.json()["changed"] is True
    assert status_edit.json()["revision"] == 3
    published_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert published_meta["governance"]["status"] == "published"
    assert published_meta["curated"]["reviewed_at"]
    curated_edit = client.put(path, json={"expected_revision": 3, "curated_notes": "Reviewed note"})
    assert curated_edit.status_code == 200 and curated_edit.json()["changed"] is True
    assert curated_edit.json()["revision"] == 4
    assert json.loads(meta_path.read_text(encoding="utf-8"))["curated"]["notes"] == "Reviewed note"


def test_spa_serving_and_health_without_auth(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    static_dir = tmp_path / "static"
    app = create_app(ws, static_dir=static_dir)
    client = TestClient(app)

    # Health endpoint works without any auth header
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["workspace_root"] == str(ws.resolve())

    # Unknown API route returns 404 JSON
    resp_404 = client.get("/api/nonexistent")
    assert resp_404.status_code == 404

    # A source checkout can serve the API before the frontend is built.
    assert "npm --prefix web run dev" in client.get("/").json()["message"]
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)
    index_html = '<div id="app"></div><script type="module" src="/assets/app.js"></script>'
    (static_dir / "index.html").write_text(index_html, encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('kb-cli')", encoding="utf-8")

    # SPA routes serve index.html
    for spa_route in ("/", "/sources", "/catalog", "/quality", "/jobs", "/config"):
        r = client.get(spa_route)
        assert r.status_code == 200
        assert r.text == index_html

    assert client.get("/assets/app.js").text == "console.log('kb-cli')"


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


def test_web_token_gate_and_spa_token_injection(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    client = TestClient(create_app(ws, static_dir=static_dir, auth_token="s3cret"))
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/catalog").status_code == 401
    assert client.get("/api/catalog", headers={"X-KB-Token": "nope"}).status_code == 401
    assert client.get("/api/catalog", headers={"X-KB-Token": "s3cret"}).status_code == 200
    assert client.get("/api/catalog", headers={"Authorization": "Bearer s3cret"}).status_code == 200

    # The served UI receives the token so its same-origin fetch calls can authenticate.
    page = client.get("/")
    assert page.status_code == 200
    assert '"s3cret"' in page.text
    assert "__KB_TOKEN__" in page.text


def test_web_refuses_non_loopback_bind_without_token(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--root", str(ws), "web", "--host", "0.0.0.0"])
    assert res.exit_code == 2
    assert "AUTH_TOKEN_REQUIRED" in res.output or "access token" in res.output.lower()

    with patch("uvicorn.run") as mock_run:
        res2 = runner.invoke(cli_app, ["--root", str(ws), "web", "--host", "0.0.0.0", "--token", "t0k"])
        assert res2.exit_code == 0, res2.output
        app_instance = mock_run.call_args.args[0]
        assert app_instance.state.auth_token == "t0k"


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

    # Valid PUT increments revision & preserves extraction block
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


def test_extraction_queue_idempotency_events_and_job_scoped_merge(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]

    # Profiles
    prof_res = client.get("/api/extraction/profiles")
    assert prof_res.status_code == 200
    assert "project-knowledge" in prof_res.json()["profiles"]

    # Single doc with stale revision -> 409
    stale_sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev + 5}], "profile_id": "project-knowledge"},
    )
    assert stale_sub.status_code == 409

    # Idempotent submission
    idem_key = "test-idem-001"
    body = {"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge", "mode": "submit"}
    sub1 = client.post("/api/extraction/jobs", headers={"Idempotency-Key": idem_key}, json=body)
    assert sub1.status_code == 202
    job_id = sub1.json()["results"][0]["job_id"]
    assert sub1.json()["results"][0]["outcome"] == "queued"

    # Replay with same Idempotency-Key returns identical response
    sub2 = client.post("/api/extraction/jobs", headers={"Idempotency-Key": idem_key}, json=body)
    assert sub2.status_code == 202
    assert sub2.json() == sub1.json()

    # Batch submission without idem key shows already_active + revision_conflict
    batch = client.post(
        "/api/extraction/jobs",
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
    detail1 = client.get(f"/api/extraction/jobs/{job_id}?after_event=0").json()
    assert len(detail1["events"]) == 1
    cursor = detail1["last_event_id"]

    # Simulate worker producing a pending_merge candidate + second event
    jdir = extraction_job_dir(ws, job_id)
    (jdir / "candidate.validated.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "items": [
                    {
                        "kind": "fact",
                        "title": "Rule 1",
                        "content": "Validated rule content.",
                        "evidences": [{"input_id": "primary", "start_line": 1, "end_line": 1, "quote": doc["content"].splitlines()[0]}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    from sqlalchemy import update as sa_update
    from kb_cli.core.models.jobs import ExtractionJob

    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == job_id)
            .values(status="pending_merge", phase="pending_merge", heartbeat_at=utc_now_iso())
        )
        append_job_event(conn, job_id, phase="pending_merge", event_type="candidate_ready", message="Candidate ready for merge.")
        conn.commit()
    finally:
        conn.close()

    detail2 = client.get(f"/api/extraction/jobs/{job_id}?after_event={cursor}").json()
    assert len(detail2["events"]) == 1
    assert detail2["events"][0]["event_type"] == "candidate_ready"

    # Merge via job_id
    merge_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": rev, "action": "accept_candidate", "job_id": job_id},
    )
    assert merge_res.status_code == 200
    assert merge_res.json()["revision"] == rev + 1

    # Verify job is succeeded and doc has standalone extraction.md without inline markers
    after_job = client.get(f"/api/extraction/jobs/{job_id}").json()
    assert after_job["job"]["status"] == "succeeded"
    after_doc = client.get(f"/api/docs/{doc_id}").json()
    assert "<!-- kb-cli:extraction:start -->" not in after_doc["content"]
    assert "## Agent 知识提炼" in (after_doc["extraction_md"] or "")
    assert after_doc["llm_processing_state"] == "current"

    # Verify Web save does not re-inject inline extraction markers
    save_res = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": after_doc["meta"]["governance"]["revision"], "content": doc["content"] + "\nHuman note.\n"},
    )
    assert save_res.status_code == 200
    saved_doc = client.get(f"/api/docs/{doc_id}").json()
    assert "<!-- kb-cli:extraction:start -->" not in saved_doc["content"]
    assert "## Agent 知识提炼" in (saved_doc["extraction_md"] or "")


def test_config_center_optimistic_lock_cross_validation_and_comment_preservation(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # 1. Cross-file validation: taxonomy referencing nonexistent profile -> 400
    tax_get = client.get("/api/config/taxonomy").json()
    tax_rev = tax_get["config_revision"]
    bad_cats = json.loads(json.dumps(tax_get["data"]["categories"]))
    bad_cats["product_doc"]["scenarios"]["requirement_spec"]["extraction_profile"] = "nonexistent-profile"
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
    good_cats["product_doc"]["scenarios"]["requirement_spec"]["extraction_profile"] = "project-knowledge"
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


def test_config_center_tag_inventory_replace_and_controlled_validation(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    tax_get = client.get("/api/config/taxonomy").json()
    rev = tax_get["config_revision"]
    tag_tax = json.loads(json.dumps(tax_get["data"]["tag_taxonomy"]))
    aliases = json.loads(json.dumps(tax_get["data"]["tag_aliases"]))
    presets = json.loads(json.dumps(tax_get["data"]["tag_presets"]))

    # 1. Controlled namespace validation rejects undeclared values in aliases, presets, and default_tags
    bad_aliases = dict(aliases, **{"bad_role": "role:nonexistent"})
    val_alias = client.post(
        "/api/config/taxonomy/validate",
        json={"expected_config_revision": rev, "patch": {"tag_aliases": bad_aliases}},
    ).json()
    assert val_alias["valid"] is False
    assert any("role:nonexistent" in e["message"] for e in val_alias["errors"])

    bad_presets = json.loads(json.dumps(presets))
    bad_presets["req"]["tags"] = ["role:nonexistent"]
    val_preset = client.post(
        "/api/config/taxonomy/validate",
        json={"expected_config_revision": rev, "patch": {"tag_presets": bad_presets}},
    ).json()
    assert val_preset["valid"] is False
    assert any("role:nonexistent" in e["message"] for e in val_preset["errors"])

    # 2. Deleting entries in tag_taxonomy / tag_aliases / tag_presets removes them from disk YAML
    tag_tax["tech"]["values"].pop("mq", None)
    aliases.pop("运维视角", None)
    presets.pop("ops", None)
    patch_res = client.patch(
        "/api/config/taxonomy",
        json={
            "expected_config_revision": rev,
            "patch": {
                "tag_taxonomy": tag_tax,
                "tag_aliases": aliases,
                "tag_presets": presets,
            },
        },
    )
    assert patch_res.status_code == 200
    reloaded = client.get("/api/config/taxonomy").json()["data"]
    assert "mq" not in reloaded["tag_taxonomy"]["tech"]["values"]
    assert "运维视角" not in reloaded["tag_aliases"]
    assert "ops" not in reloaded["tag_presets"]



def test_frontend_xss_sanitization_and_mermaid_strict_config() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    md_util = (repo_root / "web" / "src" / "utils" / "markdown.ts").read_text(encoding="utf-8")
    md_comp = (repo_root / "web" / "src" / "components" / "MarkdownPreview.vue").read_text(encoding="utf-8")
    assert "DOMPurify.sanitize" in md_util
    assert "'script'" in md_util
    assert "securityLevel: 'strict'" in md_comp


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


def test_web_submitted_job_claimed_by_worker_and_heartbeat_visible(tmp_path: Path) -> None:
    from kb_cli.core.extraction.queue import claim_next_job, upsert_worker_heartbeat

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))
    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]

    sub = client.post(
        "/api/extraction/jobs",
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


def test_web_enqueue_worker_mock_pi_validate_and_web_merge_e2e(tmp_path: Path) -> None:
    from kb_cli.core.extraction.worker import process_one_job

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # Human edit diverges from machine_body_hash so worker produces pending_merge with candidate.validated.json
    doc_before = client.get(f"/api/docs/{doc_id}").json()
    rev = doc_before["meta"]["governance"]["revision"]
    put_res = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": rev, "content": doc_before["content"] + "\nHuman note.\n"},
    )
    assert put_res.status_code == 200
    rev = put_res.json()["revision"]

    # Create mock Pi executable that writes valid candidate JSON citing primary.md
    mock_pi = tmp_path / "mock_pi.py"
    mock_pi.write_text(
        """#!/usr/bin/env python3
import json, os
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
primary_lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
snippet = next((ln for ln in primary_lines if ln.strip()), "Overview")
line_no = next((i + 1 for i, ln in enumerate(primary_lines) if ln == snippet), 1)
payload = {
    "schema_version": "1.0",
    "items": [
        {
            "kind": "fact",
            "title": "Extracted Rule",
            "content": f"Verified: {snippet}",
            "evidences": [
                {"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": snippet}
            ],
        }
    ],
}
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "provider": "anthropic",
        "model": "claude-sonnet-4-20250514",
        "content": [{"type": "text", "text": "Extraction complete."}],
        "usage": {"input": 120, "output": 45, "totalTokens": 165, "cost": {"total": 0.0012}},
    },
}), flush=True)
print(json.dumps({"type": "result", "candidate": payload}), flush=True)
""",
        encoding="utf-8",
    )
    mock_pi.chmod(0o755)

    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    w_res = process_one_job(ws, worker_id="w-e2e", lease_sec=60, pi_bin=str(mock_pi))
    assert w_res is not None
    assert w_res["status"] == "pending_merge"

    job_detail = client.get(f"/api/extraction/jobs/{job_id}").json()["job"]
    assert job_detail["model"] == "anthropic/claude-sonnet-4-20250514"
    assert job_detail["usage"]["input_tokens"] == 120
    assert job_detail["usage"]["output_tokens"] == 45
    assert job_detail["usage"]["total_tokens"] == 165

    # Web GET /api/docs/{doc_id} must render candidate.validated.json into candidate_content
    doc_pending = client.get(f"/api/docs/{doc_id}").json()
    assert doc_pending["pending_extraction_job"]["job_id"] == job_id
    assert "Extracted Rule" in doc_pending["pending_extraction_job"]["candidate_content"]

    # Web GET /api/reports/validation must include pending_merge without KeyError
    rep = client.get("/api/reports/validation")
    assert rep.status_code == 200
    assert any(p["job_id"] == job_id for p in rep.json()["pending_merge"])

    # Web POST /api/docs/{doc_id}/merge must accept worker's candidate.validated.json
    merge_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": rev, "action": "accept_candidate", "job_id": job_id},
    )
    assert merge_res.status_code == 200
    doc_after = client.get(f"/api/docs/{doc_id}").json()
    assert doc_after["llm_processing_state"] == "current"
    assert "<!-- kb-cli:extraction:start -->" not in doc_after["content"]
    assert "## Agent 知识提炼" in (doc_after["extraction_md"] or "")
    assert len(doc_after["extraction"]["items"]) == 1


def test_config_center_profile_deletion_and_source_id_validation(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # Delete profile via PATCH /api/config/workspace
    ws_get = client.get("/api/config/workspace").json()
    rev = ws_get["config_revision"]
    assert "project-knowledge" in ws_get["data"]["extraction"]["profiles"]
    patch_res = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": rev, "patch": {"extraction": {"max_concurrent_jobs": 1, "profiles": {}}}},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["data"]["extraction"]["profiles"] == {}

    # Validate sources using canonical source_id / source_type
    src_get = client.get("/api/config/sources").json()
    val_res = client.post(
        "/api/config/sources/validate",
        json={"expected_config_revision": src_get["config_revision"], "patch": {"sources": src_get["data"]["sources"]}},
    )
    assert val_res.status_code == 200
    assert val_res.json()["valid"] is True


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
    from kb_cli.cli import app as cli_app
    from typer.testing import CliRunner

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


def test_web_save_uses_extract_sections_and_search_succeeds(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]

    put_res = client.put(
        f"/api/docs/{doc_id}",
        json={
            "expected_revision": rev,
            "content": "# Auth Spec\n\n## Token Rotation\nUniqueMarkerAlpha rotation rule.\n",
        },
    )
    assert put_res.status_code == 200
    updated_doc = client.get(f"/api/docs/{doc_id}").json()
    sections = updated_doc["meta"]["sections"]
    assert sections and "heading" in sections[0] and "anchor" in sections[0]

    search_res = client.get("/api/search", params={"q": "UniqueMarkerAlpha"})
    assert search_res.status_code == 200
    hits = search_res.json()["hits"]
    assert len(hits) == 1
    assert hits[0]["doc_id"] == doc_id
    assert hits[0]["heading"] == "Token Rotation"
    assert hits[0]["file"] == "doc.md"


def test_web_merge_rejects_stale_base_fingerprint_and_marks_superseded(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]
    put_lock = client.put(f"/api/docs/{doc_id}", json={"expected_revision": rev, "lock_human_edits": True})
    rev = put_lock.json()["revision"]

    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge", "mode": "submit"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    # Simulate worker producing candidate.validated.json and moving job to pending_merge
    from kb_cli.core.extraction.queue import extraction_job_dir, open_jobs_db

    sdir = extraction_job_dir(ws, job_id)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "candidate.validated.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "items": [{"kind": "fact", "title": "Old Rule", "content": "From old base.", "evidences": []}],
            }
        ),
        encoding="utf-8",
    )
    from sqlalchemy import update as sa_update
    from kb_cli.core.models.jobs import ExtractionJob

    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == job_id)
            .values(status="pending_merge", phase="publish")
        )
        conn.commit()
    finally:
        conn.close()

    # Modify base document after job entered pending_merge
    latest_doc = client.get(f"/api/docs/{doc_id}").json()
    latest_rev = latest_doc["meta"]["governance"]["revision"]
    edit_res = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": latest_rev, "content": "# Auth Spec\n\n## Updated\nChanged body.\n"},
    )
    assert edit_res.status_code == 200
    newest_rev = edit_res.json()["revision"]

    # Attempting to merge with latest revision must fail 409 VERSION_CONFLICT
    merge_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": newest_rev, "action": "accept_proposed", "job_id": job_id},
    )
    assert merge_res.status_code == 409
    assert merge_res.json()["detail"]["code"] == "VERSION_CONFLICT"

    job_after = client.get(f"/api/extraction/jobs/{job_id}").json()["job"]
    assert job_after["status"] == "superseded"


def test_custom_merge_syncs_extraction_json_and_search_fetch_coordinates_and_staleness(tmp_path: Path) -> None:
    from kb_cli.core.search.query import fetch_doc, search_docs

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]
    put_lock = client.put(f"/api/docs/{doc_id}", json={"expected_revision": rev, "lock_human_edits": True})
    rev = put_lock.json()["revision"]

    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge", "mode": "submit"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    from kb_cli.core.extraction.queue import extraction_job_dir, open_jobs_db

    sdir = extraction_job_dir(ws, job_id)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "candidate.validated.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "items": [
                    {
                        "kind": "fact",
                        "title": "Original Agent Title",
                        "content": "Original agent content.",
                        "evidences": [{"input_id": "primary", "start_line": 1, "end_line": 2, "quote": "Expense Spec"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    from sqlalchemy import update as sa_update
    from kb_cli.core.models.jobs import ExtractionJob

    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == job_id)
            .values(status="pending_merge", phase="publish")
        )
        conn.commit()
    finally:
        conn.close()

    cur_rev = client.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]
    invalid_merge = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": cur_rev, "action": "custom", "job_id": job_id, "merged_content": "custom"},
    )
    assert invalid_merge.status_code == 400
    merge_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": cur_rev, "action": "accept_candidate", "job_id": job_id},
    )
    assert merge_res.status_code == 200

    after_doc = client.get(f"/api/docs/{doc_id}").json()
    assert after_doc["llm_processing_state"] == "current"
    assert after_doc["extraction"]["items"][0]["title"] == "Original Agent Title"
    assert "Original agent content." in after_doc["extraction"]["items"][0]["content"]

    # Search hits extraction.md with extraction.md coordinates that fetch_doc can read
    search_data, _ = search_docs(ws, query="Original agent content")
    assert len(search_data["hits"]) == 1
    hit = search_data["hits"][0]
    assert hit["file"] == "extraction.md"
    assert hit["heading"] == "业务规则与约束"
    line_no = hit["matched_lines"][0]
    fetched, _ = fetch_doc(ws, doc_id=doc_id, file=hit["file"], lines=f"{line_no}-{line_no}")
    assert "Original agent content." in fetched["content"]

    # Updating doc.md makes extraction stale -> excluded from search, but still marked stale in detail
    cur_rev2 = after_doc["meta"]["governance"]["revision"]
    upd_res = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": cur_rev2, "content": "# Auth Spec\n\n## New Body\nFreshBodyToken.\n"},
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["llm_processing_state"] == "stale"

    stale_search, _ = search_docs(ws, query="Original agent content")
    assert stale_search["hits"] == []

    # Stale doc must be accepted by mode="submit" (not skipped as already_current)
    stale_rev = upd_res.json()["revision"]
    resubmit = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": stale_rev}], "profile_id": "project-knowledge", "mode": "submit"},
    )
    assert resubmit.status_code == 202
    assert resubmit.json()["results"][0]["outcome"] == "queued"


def test_config_center_blocks_deleting_bound_profile_and_normalizes_legacy_source_fields(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # Bind project-knowledge in taxonomy
    tax_get = client.get("/api/config/taxonomy").json()
    cats = json.loads(json.dumps(tax_get["data"]["categories"]))
    cats["product_doc"]["scenarios"]["requirement_spec"]["extraction_profile"] = "project-knowledge"
    assert client.patch(
        "/api/config/taxonomy",
        json={"expected_config_revision": tax_get["config_revision"], "patch": {"categories": cats}},
    ).status_code == 200

    # Attempt to delete bound profile from workspace -> 400
    ws_get = client.get("/api/config/workspace").json()
    new_enh = json.loads(json.dumps(ws_get["data"]["extraction"]))
    new_enh["profiles"].pop("project-knowledge", None)
    del_res = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": ws_get["config_revision"], "patch": {"extraction": new_enh}},
    )
    assert del_res.status_code == 400
    errs = del_res.json()["detail"]["errors"]
    assert any("project-knowledge" in e["message"] and "product_doc/requirement_spec" in e["message"] for e in errs)

    # Legacy id/type submitted to /api/config/sources is normalized to source_id/source_type
    src_get = client.get("/api/config/sources").json()
    patch_src = client.patch(
        "/api/config/sources",
        json={
            "expected_config_revision": src_get["config_revision"],
            "data": {
                "sources": [
                    {
                        "id": "legacy-src",
                        "type": "local_dir",
                        "path": str(ws / "local_src"),
                        "path_mappings": [{"glob": "**/*.md", "doc_type": "product_doc/requirement_spec"}],
                    }
                ]
            },
        },
    )
    assert patch_src.status_code == 200
    saved_src = patch_src.json()["data"]["sources"][0]
    assert saved_src["source_id"] == "legacy-src"
    assert saved_src["source_type"] == "local_dir"
    assert "id" not in saved_src
    assert "type" not in saved_src

    sources_list = client.get("/api/sources")
    assert sources_list.status_code == 200
    assert sources_list.json()["sources"][0]["source_id"] == "legacy-src"


def test_validation_report_refresh_returns_violations_and_cli_review_updates_index(tmp_path: Path) -> None:
    from kb_cli.core.doc_utils import find_doc_dir
    from kb_cli.core.pipeline.merge_review import review_doc
    from kb_cli.core.search.query import fetch_doc, search_docs

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # 1. CLI review updates index immediately so search + fetch with returned revision works
    rev_res = review_doc(ws, doc_id=doc_id, status="published", owner="alice")
    assert rev_res["status"] == "published"
    hits = search_docs(ws, query="Expense", status="published")[0]["hits"]
    assert len(hits) == 1
    assert hits[0]["revision"] == rev_res["revision"]
    fetched, _ = fetch_doc(ws, doc_id=doc_id, revision=hits[0]["revision"])
    assert fetched["status"] == "published"

    # 2. Introduce a validation violation on disk (missing summary) and verify refresh=true returns 200 with violations
    ddir = find_doc_dir(ws, doc_id)
    assert ddir is not None
    meta_path = ddir / "doc.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["summary"] = ""
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    rep_res = client.get("/api/reports/validation?refresh=true")
    assert rep_res.status_code == 200
    val = rep_res.json()["validation"]
    assert val["passed"] is False
    assert val["violation_count"] >= 1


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


def test_default_config_excludes_llm(tmp_path: Path) -> None:
    from kb_cli.core.config import DEFAULT_KB_CLI_YAML, load_config

    assert "llm:" not in DEFAULT_KB_CLI_YAML
    ws, _ = _setup_workspace(tmp_path)
    cfg = load_config(ws)
    assert "llm" not in cfg
    client = TestClient(create_app(ws))
    ws_cfg = client.get("/api/config/workspace")
    assert ws_cfg.status_code == 200
    assert "llm" not in ws_cfg.json()["data"]
    assert "llm" not in ws_cfg.json()["effective_scope"]


def test_extraction_profile_verify_endpoint_and_extended_fields(tmp_path: Path) -> None:
    from kb_cli.core.extraction.profiles import resolve_profile, snapshot_profile_to_dir

    ws, _ = _setup_workspace(tmp_path)
    # Create a workspace skill so skill loading check resolves it
    skill_dir = ws / "skills" / "extraction" / "extract-project-knowledge"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: extract-project-knowledge\n---\n# Extract\n", encoding="utf-8")

    # Create a mock pi executable supporting --version, --list-models, and -p
    mock_pi = tmp_path / "mock-pi"
    mock_pi.write_text(
        """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
if "--version" in args:
    print("1.7.0")
    sys.exit(0)
if "--list-models" in args:
    print("provider  model            context  max-out  thinking  images")
    print("deepseek  deepseek-flash   1M       384K     yes       yes")
    sys.exit(0)
print('{"ok": true}')
""",
        encoding="utf-8",
    )
    mock_pi.chmod(0o755)

    client = TestClient(create_app(ws))

    # 1. Valid profile with mock pi
    ok_res = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "project-knowledge",
            "profile": {
                "agent": "pi",
                "agent_bin": str(mock_pi),
                "provider": "deepseek",
                "model": "deepseek-flash",
                "thinking": "medium",
                "tools": "read,write",
                "system_prompt": "Always output strict JSON.",
                "prompt": "Extract facts carefully.",
                "skills": ["extract-project-knowledge"],
                "timeout_sec": 300,
                "max_attempts": 2,
                "max_concurrency": 2,
            },
        },
    )
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert body["ok"] is True
    assert body["checks"]["agent"]["status"] == "ok"
    assert body["checks"]["agent"]["version"] == "1.7.0"
    assert body["checks"]["model"]["status"] == "ok"
    assert body["checks"]["skills"]["status"] == "ok"
    assert body["checks"]["skills"]["loaded"][0]["source"] == "workspace"
    assert body["checks"]["prompts"]["system_prompt_injected"] is True
    assert "--append-system-prompt" in body["checks"]["prompts"]["command_preview"]
    assert "--provider deepseek" in body["checks"]["prompts"]["command_preview"]
    assert "--thinking medium" in body["checks"]["prompts"]["command_preview"]
    assert "--tools read,write" in body["checks"]["prompts"]["command_preview"]

    # 2. Missing agent binary and missing skill report errors cleanly
    bad_res = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "broken",
            "profile": {
                "agent": "pi",
                "agent_bin": str(tmp_path / "nonexistent-pi"),
                "model": "deepseek-flash",
                "skills": ["missing-skill-xyz"],
            },
        },
    )
    assert bad_res.status_code == 200
    bad_body = bad_res.json()
    assert bad_body["ok"] is False
    assert bad_body["checks"]["agent"]["status"] == "error"
    assert bad_body["checks"]["skills"]["status"] == "error"

    # 3. Verify resolve_profile & snapshot_profile_to_dir persist extended fields
    kb_yaml = ws / "kb-cli.yaml"
    kb_yaml.write_text(
        kb_yaml.read_text(encoding="utf-8")
        + "\n      provider: deepseek\n      thinking: low\n      tools: read\n      system_prompt: Strict mode\n      agent_bin: "
        + str(mock_pi)
        + "\n",
        encoding="utf-8",
    )
    resolved = resolve_profile(ws, category="product_doc", scenario="requirement_spec", explicit_profile="project-knowledge")
    assert resolved is not None
    assert resolved.provider == "deepseek"
    assert resolved.thinking == "low"
    assert resolved.tools == "read"
    assert resolved.system_prompt == "Strict mode"
    assert resolved.agent_bin == str(mock_pi)
    snap_dir = tmp_path / "snap"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snapshot_profile_to_dir(resolved, snap_dir)
    snapped_meta = json.loads((snap_dir / "profile.json").read_text(encoding="utf-8"))
    assert snapped_meta["provider"] == "deepseek"
    assert snapped_meta["system_prompt"] == "Strict mode"
    assert snapped_meta["agent_bin"] == str(mock_pi)
    assert (snap_dir / ".agents" / "skills" / "extract-project-knowledge" / "SKILL.md").is_file()

    # 4. Verify ACP mode inlines skill contents and lists set_config_option in command preview
    acp_verify = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "acp-prof",
            "profile": {
                "agent": "acp",
                "agent_bin": str(mock_pi),
                "model": "deepseek-flash",
                "system_prompt": "ACP sys",
                "skills": ["extract-project-knowledge"],
            },
        },
    )
    assert acp_verify.status_code == 200
    acp_body = acp_verify.json()
    assert acp_body["ok"] is True
    assert "<skill path=" in acp_body["checks"]["prompts"]["rendered_prompt_preview"]
    assert "name: extract-project-knowledge" in acp_body["checks"]["prompts"]["rendered_prompt_preview"]
    assert "session/set_config_option" in acp_body["checks"]["prompts"]["command_preview"]

    # 5. Verify multi-token npx-style agent_bin command resolution with leading ENV=VAL
    npx_like_verify = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "acp-npx",
            "profile": {
                "agent": "acp",
                "agent_bin": f"CODEX_PATH=/usr/local/bin/codex python3 -u {mock_pi}",
                "model": "gpt-5",
                "skills": ["extract-project-knowledge"],
            },
        },
    )
    assert npx_like_verify.status_code == 200
    npx_body = npx_like_verify.json()
    assert npx_body["ok"] is True
    assert npx_body["checks"]["agent"]["status"] == "ok"
    assert npx_body["checks"]["agent"]["env"] == {"CODEX_PATH": "/usr/local/bin/codex"}
    assert npx_body["checks"]["agent"]["command"][0] == "python3"
    assert npx_body["checks"]["agent"]["command"][1:] == ["-u", str(mock_pi)]

    # 6. Verify ACP model list discovery from configOptions and models.availableModels (strict init-before-session/new)
    mock_acp = tmp_path / "mock-acp.py"
    mock_acp.write_text(
        """#!/usr/bin/env python3
import json, sys
from pathlib import Path

initialized = False
for line in sys.stdin:
    req = json.loads(line)
    rid = req.get("id")
    if req.get("method") == "initialize":
        initialized = True
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif req.get("method") == "session/new":
        assert Path(req["params"]["cwd"]) == Path.cwd()
        assert Path.cwd().name == "kb"
        if not initialized:
            print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "not initialized"}}), flush=True)
            break
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": "s1",
                "configOptions": [{
                    "id": "model",
                    "category": "model",
                    "options": [
                        {"value": "deepseek/deepseek-flash", "name": "deepseek-flash"},
                        {
                            "group": "deepseek-official",
                            "name": "DeepSeek",
                            "options": [
                                {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                            ],
                        },
                    ],
                }],
                "models": {
                    "availableModels": [
                        {"modelId": "gpt-6.2-sol[medium]", "name": "6.2 Sol (medium)"},
                    ],
                },
            },
        }), flush=True)
        break
""",
        encoding="utf-8",
    )
    mock_acp.chmod(0o755)
    acp_models_res = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "acp-models",
            "profile": {
                "agent": "acp",
                "agent_bin": f"python3 -u {mock_acp}",
                "model": "deepseek-flash",
                "skills": ["extract-project-knowledge"],
            },
        },
    )
    assert acp_models_res.status_code == 200
    acp_models_body = acp_models_res.json()
    assert acp_models_body["ok"] is True
    assert acp_models_body["checks"]["model"]["status"] == "ok"
    assert len(acp_models_body["available_models"]) == 3
    assert acp_models_body["available_models"][0]["provider"] == "deepseek"
    assert acp_models_body["available_models"][0]["model"] == "deepseek-flash"
    assert acp_models_body["available_models"][1]["provider"] == "deepseek-official"
    assert acp_models_body["available_models"][1]["model"] == "deepseek-v4-pro"
    assert acp_models_body["available_models"][2]["provider"] == ""
    assert acp_models_body["available_models"][2]["model"] == "gpt-6.2-sol[medium]"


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


def test_extraction_skills_crud_and_inherited_readonly(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    proj_skill = ws / ".agents" / "skills" / "proj-domain-guide"
    proj_skill.mkdir(parents=True, exist_ok=True)
    (proj_skill / "SKILL.md").write_text(
        "---\nname: proj-domain-guide\ndescription: Inherited project skill\n---\n\n# Guide\n",
        encoding="utf-8",
    )

    client = TestClient(create_app(ws))
    lst = client.get("/api/extraction/skills")
    assert lst.status_code == 200
    by_id = {s["skill_id"]: s for s in lst.json()["skills"]}
    assert "extract-project-knowledge" in by_id
    assert by_id["extract-project-knowledge"]["editable"] is False
    assert by_id["proj-domain-guide"]["editable"] is False
    assert by_id["proj-domain-guide"]["origin"] == "project"

    # Editing or deleting inherited skill -> 403
    assert client.put("/api/extraction/skills/proj-domain-guide", json={"content": "hack"}).status_code == 403
    assert client.delete("/api/extraction/skills/proj-domain-guide").status_code == 403

    # Creating, updating, and deleting workspace skill -> 200
    create_res = client.put(
        "/api/extraction/skills/product-custom-rule",
        json={"content": "---\nname: product-custom-rule\ndescription: Custom rule\n---\n\n# Rule v1\n"},
    )
    assert create_res.status_code == 200
    assert create_res.json()["skill"]["editable"] is True
    assert create_res.json()["skill"]["origin"] == "workspace"

    del_res = client.delete("/api/extraction/skills/product-custom-rule")
    assert del_res.status_code == 200
    assert not (ws / "skills" / "extraction" / "product-custom-rule").exists()


def test_default_search_includes_draft_and_web_review_matches_cli(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))
    path = f"/api/docs/{doc_id}"
    assert client.get("/api/search", params={"q": "VP"}).json()["hits"][0]["status"] == "draft"
    assert client.get("/api/search", params={"q": "VP", "status": "published"}).json()["hits"] == []

    runner = CliRunner()
    cli = runner.invoke(cli_app, ["--root", str(ws), "review", doc_id, "--status", "published"])
    assert cli.exit_code == 0, cli.output
    (tmp_path / "local_docs" / "expense_spec.md").write_text("# Updated\n\nVP approval changed.\n", encoding="utf-8")
    run_pipeline(ws, source_id="local-prod")

    doc = client.get(path).json()
    assert doc["meta"]["governance"]["update_state"] == "needs_review"
    response = client.put(path, json={"expected_revision": doc["meta"]["governance"]["revision"], "status": "published"})
    assert response.status_code == 200
    reviewed = client.get(path).json()["meta"]
    assert reviewed["governance"]["status"] == "published"
    assert reviewed["governance"]["update_state"] == "synced"
    assert reviewed["curated"]["reviewed_at"]
    assert client.get("/api/reports/validation").json()["needs_review"] == []

    response = client.put(path, json={
        "expected_revision": reviewed["governance"]["revision"], "content": "# Edited\n\nVP approval required.\n",
    })
    assert response.status_code == 200
    assert client.get(path).json()["meta"]["governance"]["update_state"] == "needs_review"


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


def test_rejected_replacement_preserves_the_accepted_version(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))
    path = f"/api/docs/{doc_id}"
    before = client.get(path).json()
    sync_state = ws / "kb" / "sources" / "sync-state.json"
    original_watermark = sync_state.read_bytes()
    response = client.post(
        f"{path}/upload",
        files={"file": ("replacement.docx", b"invalid office package", "application/octet-stream")},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "INGEST_FAILED"
    after = client.get(path).json()
    assert (after["meta"], after["content"]) == (before["meta"], before["content"])
    assert sync_state.read_bytes() == original_watermark
    assert not list((ws / "kb" / "sources" / "staging" / "uploads").rglob("*"))
    assert not (ws / "kb" / "sources" / "archive" / doc_id).exists()


def test_knowledge_edges_add_edit_delete_and_error_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml
    from kb_cli.core.pipeline.merge_review import merge_doc
    from kb_cli.core.search import index as index_mod
    from kb_cli.core.search.knowledge_graph import stable_edge_id

    runner = CliRunner()
    ws = tmp_path / "ws-edges"
    assert runner.invoke(cli_app, ["init", "--dir", str(ws)]).exit_code == 0
    docs_dir = ws / "kb" / "sources" / "files" / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "a.md").write_text("# Doc A\n\n## 1. Overview\n\nMentions ERR_SHARED_01.\n", encoding="utf-8")
    (docs_dir / "b.md").write_text("# Doc B\n\n## 1. Overview\n\nAlso mentions ERR_SHARED_01.\n", encoding="utf-8")
    (docs_dir / "c.md").write_text("# Doc C\n\n## 1. Overview\n\nStandalone doc.\n", encoding="utf-8")
    (docs_dir / "dep.md").write_text("# Doc Dep\n\n## 1. Overview\n\nWill be deprecated.\n", encoding="utf-8")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "docs",
                "source_type": "local_dir",
                "path": "kb/sources/files/docs",
                "path_mappings": [{"glob": "**/*.md", "category": "product_doc", "scenario": "tech_design"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    assert runner.invoke(cli_app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    client = TestClient(create_app(ws))
    cat = client.get("/api/catalog").json()["docs"]
    by_title = {d["title"]: d["doc_id"] for d in cat}
    doc_a, doc_b, doc_c, doc_dep = by_title["Doc A"], by_title["Doc B"], by_title["Doc C"], by_title["Doc Dep"]
    assert runner.invoke(cli_app, ["--root", str(ws), "review", doc_dep, "--status", "deprecated"]).exit_code == 0
    assert runner.invoke(cli_app, ["--root", str(ws), "index"]).exit_code == 0

    # Legacy actions and legacy routes are removed
    for legacy_act in ("confirm", "withdraw", "reject", "restore"):
        r_leg = client.post("/api/knowledge/edges", json={
            "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "references",
            "expected_revision": 1, "action": legacy_act,
        })
        assert r_leg.status_code == 400
        assert r_leg.json()["detail"]["code"] == "INVALID_ACTION"
    assert client.post(f"/api/docs/{doc_a}/relations", json={
        "target_doc_id": doc_c, "relation_type": "references", "expected_revision": 1,
    }).status_code in (404, 405)

    # 409 DOC_DEPRECATED on add
    r_dep = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_dep, "predicate": "references",
        "expected_revision": 1, "action": "add",
    })
    assert r_dep.status_code == 409
    assert r_dep.json()["detail"]["code"] == "DOC_DEPRECATED"

    # 1. Pure human edge: add, edit (and 409 REVISION_MISMATCH), physical delete with zero tombstone
    r_add = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "depends_on",
        "expected_revision": 1, "action": "add", "note": "initial",
    })
    assert r_add.status_code == 200
    assert r_add.json()["revision"] == 2
    ac_edge_id = r_add.json()["edge_id"]

    r_stale = client.post("/api/knowledge/edges", json={
        "edge_id": ac_edge_id, "predicate": "depends_on", "expected_revision": 1,
        "action": "edit", "note": "stale",
    })
    assert r_stale.status_code == 409
    assert r_stale.json()["detail"]["code"] == "REVISION_MISMATCH"

    r_edit = client.post("/api/knowledge/edges", json={
        "edge_id": ac_edge_id, "predicate": "depends_on", "expected_revision": 2,
        "action": "edit", "note": "updated note",
    })
    assert r_edit.status_code == 200
    assert r_edit.json()["revision"] == 3

    r_del_human = client.post("/api/knowledge/edges", json={
        "edge_id": ac_edge_id, "expected_revision": 3, "action": "delete",
    })
    assert r_del_human.status_code == 200
    assert r_del_human.json()["revision"] == 4
    reviews_path = ws / "kb" / "edge-reviews.json"
    assert not reviews_path.exists() or ac_edge_id not in json.loads(reviews_path.read_text(encoding="utf-8"))
    assert runner.invoke(cli_app, ["--root", str(ws), "index", "--rebuild"]).exit_code == 0
    assert not any(
        e["edge_id"] == ac_edge_id
        for e in client.get("/api/knowledge/edges", params={"node_id": f"doc:{doc_a}"}).json()["edges"]
    )

    # 2. Pure machine edge (doc -> entity): delete preserves document revision
    entity_edges = [
        e for e in client.get("/api/knowledge/edges", params={"node_id": f"doc:{doc_a}"}).json()["edges"]
        if str(e["target_node_id"]).startswith("entity:")
    ]
    assert entity_edges
    ent_edge_id = entity_edges[0]["edge_id"]
    rev_before = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]
    r_del_mach = client.post("/api/knowledge/edges", json={"edge_id": ent_edge_id, "expected_revision": rev_before, "action": "delete"})
    assert r_del_mach.status_code == 200
    assert client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"] == rev_before

    # 3. Mixed edge (metadata + inferred): add -> delete writes exclusion first, retry completes cleanup, re-add clears exclusion
    rev_a = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]
    r_mix_add = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_b, "predicate": "references",
        "expected_revision": rev_a, "action": "add", "note": "mixed",
    })
    assert r_mix_add.status_code == 200
    mix_edge_id = r_mix_add.json()["edge_id"]
    rev_a = r_mix_add.json()["revision"]

    # Simulate interrupted delete: exclusion persisted in edge-reviews.json while relations[] still has the entry
    from kb_cli.core.search.knowledge_graph import save_edge_review
    save_edge_review(ws, mix_edge_id, review_state="rejected", actor={"actor_id": "test"})
    assert runner.invoke(cli_app, ["--root", str(ws), "index"]).exit_code == 0
    r_retry = client.post("/api/knowledge/edges", json={
        "edge_id": mix_edge_id, "source_doc_id": doc_a, "target_doc_id": doc_b,
        "predicate": "references", "expected_revision": rev_a, "action": "delete",
    })
    assert r_retry.status_code == 200
    assert r_retry.json()["revision"] == rev_a + 1
    rev_a = r_retry.json()["revision"]
    # Second retry is idempotent 200
    r_idem = client.post("/api/knowledge/edges", json={
        "edge_id": mix_edge_id, "source_doc_id": doc_a, "target_doc_id": doc_b,
        "predicate": "references", "expected_revision": rev_a, "action": "delete",
    })
    assert r_idem.status_code == 200

    # Re-add clears prior exclusion on the mixed edge
    r_readd = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_b, "predicate": "references",
        "expected_revision": rev_a, "action": "add", "note": "restored",
    })
    assert r_readd.status_code == 200
    rev_a = r_readd.json()["revision"]
    assert mix_edge_id not in json.loads(reviews_path.read_text(encoding="utf-8"))

    # 4. 404 EDGE_NOT_FOUND for unknown edge_id
    r_404 = client.post("/api/knowledge/edges", json={
        "edge_id": "edge_does_not_exist", "action": "delete",
    })
    assert r_404.status_code == 404
    assert r_404.json()["detail"]["code"] == "EDGE_NOT_FOUND"

    # 5. Simulated post-write index refresh failure -> 503 GRAPH_PROJECTION_PENDING -> kb-cli index recovery
    with monkeypatch.context() as mp:
        mp.setattr(index_mod, "run_index", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
        r_pend = client.post("/api/knowledge/edges", json={
            "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "references",
            "expected_revision": rev_a, "action": "add",
        })
        assert r_pend.status_code == 503
        assert r_pend.json()["detail"]["code"] == "GRAPH_PROJECTION_PENDING"
    assert runner.invoke(cli_app, ["--root", str(ws), "index"]).exit_code == 0
    rev_a = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]

    # 6. Post-staging relation edits survive merge --accept-proposed (Task 4.3)
    put_edit = client.put(f"/api/docs/{doc_a}", json={"expected_revision": rev_a, "content": "# Doc A\n\n## 1. Overview\n\nHuman edit before upstream v2.\n"})
    assert put_edit.status_code == 200
    (docs_dir / "a.md").write_text("# Doc A\n\n## 1. Overview\n\nUpstream v2.\n", encoding="utf-8")
    runner.invoke(cli_app, ["--root", str(ws), "pipeline", "run", "--all"])
    rev_locked = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]
    r_post_stage = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "implements",
        "expected_revision": rev_locked, "action": "add", "note": "post-stage",
    })
    assert r_post_stage.status_code == 200
    merge_doc(ws, doc_id=doc_a, accept_proposed=True)
    merged_rels = client.get(f"/api/docs/{doc_a}").json()["meta"]["relations"]
    assert any(r["type"] == "implements" and r["target_doc_id"] == doc_c for r in merged_rels)

    # 7. EDGE_REVIEWS_CORRUPT blocks mutations
    reviews_path.write_text("{corrupt json", encoding="utf-8")
    r_corrupt = client.post("/api/knowledge/edges", json={
        "edge_id": stable_edge_id(doc_a, "implements", doc_c),
        "expected_revision": client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"],
        "action": "delete",
    })
    assert r_corrupt.status_code == 409
    assert r_corrupt.json()["detail"]["code"] == "EDGE_REVIEWS_CORRUPT"


def test_cli_web_submit_retry_parity_and_superseded_guard(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    profs = client.get("/api/extraction/profiles").json()
    assert "acp" in profs["available_agents"]

    rev = client.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]
    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]
    assert job_id.startswith("enh-")

    from sqlalchemy import update as sa_update
    from kb_cli.core.models.jobs import ExtractionJob

    # Failed job retry copies snapshot directory instead of sharing snapshot_dir.
    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == job_id)
            .values(status="failed", active_doc_id=None)
        )
        conn.commit()
    finally:
        conn.close()

    retried = client.post(f"/api/extraction/jobs/{job_id}/retry")
    assert retried.status_code == 202
    retry_id = retried.json()["job_id"]
    assert retry_id.startswith("enh-") and retry_id != job_id
    assert retried.json()["snapshot_dir"] != str(extraction_job_dir(ws, job_id))
    assert (Path(retried.json()["snapshot_dir"]) / "inputs" / "manifest.json").is_file()

    # Superseded job cannot be retried via Web or CLI.
    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == retry_id)
            .values(status="superseded", active_doc_id=None)
        )
        conn.commit()
    finally:
        conn.close()
    sup_retry = client.post(f"/api/extraction/jobs/{retry_id}/retry")
    assert sup_retry.status_code == 409
    assert sup_retry.json()["detail"]["code"] == "INVALID_JOB_STATE"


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


def test_remote_worker_streams_turn_events_and_normalized_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from kb_cli.core.extraction.worker import run_remote_worker

    ws, doc_id = _setup_workspace(tmp_path)
    app = create_app(ws, start_builtin_worker=False)
    client = TestClient(app)
    rev = client.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]

    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    mock_pi = tmp_path / "mock_remote_pi.py"
    mock_pi.write_text(
        """#!/usr/bin/env python3
import json, os
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
primary_lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
snippet = next((ln for ln in primary_lines if ln.strip()), "Overview")
line_no = next((i + 1 for i, ln in enumerate(primary_lines) if ln == snippet), 1)
print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Analyzing document..."}}), flush=True)
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "content": [{"type": "text", "text": "Analyzing document... done."}],
        "usage": {"inputTokens": 200, "outputTokens": 50, "totalTokens": 250, "cost": 0.0025},
    },
}), flush=True)
print(json.dumps({"type": "agent_end", "messages": [{"role": "assistant"}]}), flush=True)
print(json.dumps({"type": "result", "candidate": {
    "schema_version": "1.0",
    "items": [{"kind": "fact", "title": "Remote Rule", "content": "Extracted remotely.", "evidences": [{"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": snippet}]}],
}}), flush=True)
""",
        encoding="utf-8",
    )
    mock_pi.chmod(0o755)

    # Route httpx.Client used by run_remote_worker through FastAPI TestClient
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: TestClient(app))
    res = run_remote_worker("http://testserver:8765", worker_id="w-remote-test", once=True, pi_bin=str(mock_pi))
    assert res["processed_count"] == 1
    assert res["results"][0]["status"] == "succeeded"

    detail = client.get(f"/api/extraction/jobs/{job_id}").json()
    assert detail["job"]["model"] == "openai/gpt-4o-mini"
    assert detail["job"]["usage"]["input_tokens"] == 200
    assert detail["job"]["usage"]["output_tokens"] == 50
    assert detail["job"]["usage"]["total_tokens"] == 250
    event_types = [e["event_type"] for e in detail["events"]]
    assert "message_update" in event_types
    assert "agent_end" in event_types


def test_machine_body_hash_all_seven_scenarios_and_relation_preservation(tmp_path: Path) -> None:
    import pytest
    from kb_cli.core.envelope import KBError
    from kb_cli.core.pipeline.meta import compute_body_hash
    from kb_cli.core.pipeline.runner import run_pipeline

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # 1. Initial ingest sets machine_body_hash == sha256(doc.md)
    doc0 = client.get(f"/api/docs/{doc_id}").json()
    src_file = Path(doc0["meta"]["source"]["raw_path"])
    orig_source_hash = doc0["meta"]["source"]["content_hash"]
    orig_machine_hash = doc0["meta"]["governance"]["machine_body_hash"]
    assert orig_machine_hash == compute_body_hash(doc0["content"])

    # 2. Unedited overwrite: upstream change overwrites directly & updates both hashes
    src_file.write_text("# Auth Spec\n\n## Overview\nUpstream v2.\n", encoding="utf-8")
    run_pipeline(ws)
    doc1 = client.get(f"/api/docs/{doc_id}").json()
    assert "Upstream v2." in doc1["content"]
    assert doc1["meta"]["source"]["content_hash"] != orig_source_hash
    assert doc1["meta"]["governance"]["machine_body_hash"] == compute_body_hash(doc1["content"])
    assert doc1["proposed_md"] is None

    # 3. Human edit: preserves source.content_hash and machine_body_hash
    rev1 = doc1["meta"]["governance"]["revision"]
    src_hash_v2 = doc1["meta"]["source"]["content_hash"]
    mach_hash_v2 = doc1["meta"]["governance"]["machine_body_hash"]
    put_res = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": rev1, "content": "# Auth Spec\n\n## Overview\nHuman edited v2.\n"},
    )
    assert put_res.status_code == 200
    doc2 = client.get(f"/api/docs/{doc_id}").json()
    assert doc2["meta"]["source"]["content_hash"] == src_hash_v2
    assert doc2["meta"]["governance"]["machine_body_hash"] == mach_hash_v2

    # 4. Edited -> upstream change automatically generates .proposed
    src_file.write_text("# Auth Spec\n\n## Overview\nUpstream v3.\n", encoding="utf-8")
    with pytest.raises(KBError) as exc_lock:
        run_pipeline(ws)
    assert exc_lock.value.code == "HUMAN_LOCK_CONFLICT"
    doc3 = client.get(f"/api/docs/{doc_id}").json()
    assert "Human edited v2." in doc3["content"]
    assert "Upstream v3." in (doc3["proposed_md"] or "")

    # 5. Custom merge: saves custom body, updates source.content_hash, sets machine_body_hash = sha256(proposed_md)
    # Also add a relation to a real doc before merge to verify post-staging relation preservation.
    (src_file.parent / "other.md").write_text("# Other\n\n## Overview\nTarget doc.\n", encoding="utf-8")
    run_pipeline(ws)
    other_id = next(
        d.name for d in (ws / "kb" / "docs" / "product_doc" / "requirement_spec").iterdir() if d.name != doc_id
    )
    ddir = next((ws / "kb" / "docs").glob(f"*/*/{doc_id}"))
    m = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
    m["relations"] = [{"type": "references", "target_doc_id": other_id}]
    (ddir / "doc.meta.json").write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")

    rev3 = doc3["meta"]["governance"]["revision"]
    proposed_hash_v3 = compute_body_hash(doc3["proposed_md"])
    custom_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": rev3, "action": "custom", "merged_content": "# Auth Spec\n\n## Overview\nCustom merged v3.\n"},
    )
    assert custom_res.status_code == 200
    doc4 = client.get(f"/api/docs/{doc_id}").json()
    assert "Custom merged v3." in doc4["content"]
    assert doc4["meta"]["governance"]["machine_body_hash"] == proposed_hash_v3
    assert any(r["target_doc_id"] == other_id for r in doc4["meta"]["relations"])

    # Subsequent upstream update after custom merge MUST still trigger .proposed!
    src_file.write_text("# Auth Spec\n\n## Overview\nUpstream v4.\n", encoding="utf-8")
    with pytest.raises(KBError) as exc_v4:
        run_pipeline(ws)
    assert exc_v4.value.code == "HUMAN_LOCK_CONFLICT"
    doc5 = client.get(f"/api/docs/{doc_id}").json()
    assert "Upstream v4." in (doc5["proposed_md"] or "")

    # 6. keep_human: preserves human body & machine_body_hash, ignores v4
    rev5 = doc5["meta"]["governance"]["revision"]
    keep_res = client.post(f"/api/docs/{doc_id}/merge", json={"expected_revision": rev5, "action": "keep_human"})
    assert keep_res.status_code == 200
    doc6 = client.get(f"/api/docs/{doc_id}").json()
    assert "Custom merged v3." in doc6["content"]
    assert doc6["meta"]["governance"]["machine_body_hash"] == proposed_hash_v3

    # 7. accept_proposed: resets machine_body_hash to accepted baseline & preserves relations
    src_file.write_text("# Auth Spec\n\n## Overview\nUpstream v5.\n", encoding="utf-8")
    with pytest.raises(KBError) as exc_v5:
        run_pipeline(ws)
    assert exc_v5.value.code == "HUMAN_LOCK_CONFLICT"
    doc7 = client.get(f"/api/docs/{doc_id}").json()
    acc_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": doc7["meta"]["governance"]["revision"], "action": "accept_proposed"},
    )
    assert acc_res.status_code == 200
    doc8 = client.get(f"/api/docs/{doc_id}").json()
    assert "Upstream v5." in doc8["content"]
    assert doc8["meta"]["governance"]["machine_body_hash"] == compute_body_hash(doc8["content"])
    assert any(r["target_doc_id"] == other_id for r in doc8["meta"]["relations"])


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


def test_web_search_fetch_and_expand_chain_apis(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    with TestClient(create_app(ws)) as client:
        search_res = client.get("/api/search", params={"q": "Expense", "include_symbols": "true"})
        assert search_res.status_code == 200
        hits = search_res.json()["hits"]
        assert any(h["doc_id"] == doc_id for h in hits)

        fetch_res = client.get(f"/api/docs/{doc_id}/fetch", params={"file": "doc.md", "lines": "1-5"})
        assert fetch_res.status_code == 200
        fetch_payload = fetch_res.json()
        assert fetch_payload["ok"] is True
        assert fetch_payload["file"] == "doc.md"
        assert fetch_payload["start_line"] == 1
        assert fetch_payload["end_line"] >= 1
        assert "Expense Spec" in fetch_payload["content"]

        expand_res = client.get(f"/api/docs/{doc_id}/expand", params={"depth": 1, "direction": "both"})
        assert expand_res.status_code == 200
        expand_payload = expand_res.json()
        assert expand_payload["doc_id"] == doc_id
        assert isinstance(expand_payload["explicit_relations"], list)
        assert isinstance(expand_payload["shared_entity_candidates"], list)
