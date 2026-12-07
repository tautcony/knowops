"""Tests for Web document CRUD, optimistic locking, merge, search chain, and review APIs."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app as cli_app
from kb_cli.core.config import init_workspace
from kb_cli.core.extraction.queue import extraction_job_dir, open_jobs_db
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



def test_machine_body_hash_all_seven_scenarios_and_relation_preservation(tmp_path: Path) -> None:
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

