"""Tests for extraction reference selection, freezing, provenance, and reference-driven staleness."""

from __future__ import annotations

import json
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.config import init_workspace
from kb_cli.core.db import index_db_file
from kb_cli.core.envelope import KBError
from kb_cli.core.extraction.queue import (
    cancel_job,
    claim_next_job,
    get_job_status,
    jobs_db_path,
    list_jobs,
    submit_job,
)
from kb_cli.core.extraction.references import (
    PENDING_REFERENCE_DIR,
    REFERENCE_MODE_AUTO,
    REFERENCE_MODE_EXPLICIT,
    cited_references,
    load_manifest,
    prepare_job_references,
    select_reference_docs,
)
from kb_cli.core.extraction.state import compute_llm_processing_state
from kb_cli.core.extraction.validator import load_snapshot_inputs
from kb_cli.core.extraction.worker import process_one_job
from kb_cli.core.search.index import run_index

runner = CliRunner()


def _invoke_json(ws: Path, args: list[str], expect_exit: int = 0) -> dict:
    res = runner.invoke(app, ["--root", str(ws), *args, "--json"])
    assert res.exit_code == expect_exit, f"cmd={args} exit={res.exit_code} out={res.output}"
    return json.loads(res.output)


def _setup_workspace(ws: Path) -> None:
    init_workspace(ws)
    cfg = yaml.safe_load((ws / "kb-cli.yaml").read_text(encoding="utf-8"))
    cfg["extraction"] = {
        "max_concurrent_jobs": 1,
        "profiles": {
            "project-knowledge": {
                "agent": "pi",
                "model": "openai/gpt-4o-mini",
                "startup_prompt": "Extract business rules and evidence.",
                "skills": ["extract-project-knowledge"],
                "timeout_sec": 30,
                "max_attempts": 2,
            }
        },
    }
    (ws / "kb-cli.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    tax = yaml.safe_load((ws / "rules" / "taxonomy.yaml").read_text(encoding="utf-8"))
    tax["categories"]["product_doc"]["scenarios"]["requirement_spec"]["extraction_profile"] = "project-knowledge"
    (ws / "rules" / "taxonomy.yaml").write_text(yaml.safe_dump(tax, allow_unicode=True), encoding="utf-8")


def _add_doc(ws: Path, base: Path, doc_id: str, text: str) -> str:
    f = base / f"{doc_id}.md"
    f.write_text(text, encoding="utf-8")
    _invoke_json(ws, ["ingest", "--path", str(f), "--type", "product_doc/requirement_spec", "--doc", doc_id])
    _invoke_json(ws, ["normalize", "--doc", doc_id])
    _invoke_json(ws, ["meta", "--doc", doc_id])
    return doc_id


def _doc_dir(ws: Path, doc_id: str) -> Path:
    matches = list((ws / "kb" / "docs").glob(f"*/*/{doc_id}"))
    assert matches, f"doc dir for {doc_id} not found"
    return matches[0]


def _doc_meta(ws: Path, doc_id: str) -> dict:
    return json.loads((_doc_dir(ws, doc_id) / "doc.meta.json").read_text(encoding="utf-8"))


def _write_mock_pi(path: Path, *, max_refs: int = 1) -> Path:
    """Mock pi agent that cites primary plus the first frozen reference."""
    code = f"""#!/usr/bin/env python3
import json, os
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
manifest = json.loads((snap / "inputs" / "manifest.json").read_text(encoding="utf-8"))
refs = [i for i in manifest.get("inputs") or [] if i.get("role") == "reference"]

def first_line(rel, needle=None):
    lines = (snap / rel).read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(lines):
        if line.strip() and (needle is None or needle in line):
            return idx + 1, line.strip()
    return 1, (lines[0] if lines else "empty")

p_no, p_quote = first_line("inputs/primary.md")
items = [{{
    "kind": "fact",
    "title": "Primary Rule",
    "content": "Rule extracted from the primary document.",
    "evidences": [{{"input_id": "primary", "start_line": p_no, "end_line": p_no, "quote": p_quote}}],
}}]
for ref in refs[:{max_refs}]:
    r_no, r_quote = first_line(ref["file"], "PAY-4021")
    items.append({{
        "kind": "fact",
        "title": "Reference Rule",
        "content": "Rule extracted from a frozen reference document.",
        "evidences": [{{"input_id": ref["input_id"], "start_line": r_no, "end_line": r_no, "quote": r_quote}}],
    }})
print(json.dumps({{"type": "result", "candidate": {{"schema_version": "1.0", "items": items}}}}))
"""
    path.write_text(code, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _commit_doc(ws: Path, source_file: Path, doc_id: str, doc_type: str) -> str:
    _invoke_json(ws, ["ingest", "--path", str(source_file), "--type", doc_type, "--doc", doc_id])
    _invoke_json(ws, ["normalize", "--doc", doc_id])
    _invoke_json(ws, ["meta", "--doc", doc_id])
    return doc_id


def _claim(ws: Path) -> dict:
    job = claim_next_job(ws, worker_id="w-prepare", lease_sec=60)
    assert job is not None
    return job


def test_reference_selection_ranking_verification_and_budget(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace(ws)
    base = tmp_path / "files"
    base.mkdir()

    _add_doc(ws, base, "doc-primary", "# Primary\n\n接口返回 PAY-4021 与 PAY-7000 两类错误。\n")
    _add_doc(ws, base, "doc-design-a", "# Design A\n\nPAY-4021 的接口契约与重试约定。\n")
    _add_doc(ws, base, "doc-design-b", "# Design B\n\nPAY-7000 的批量处理约束。\n")
    _add_doc(ws, base, "doc-noise", "# Noise\n\n与本主题无关的运营周报。\n")
    _invoke_json(ws, ["index"])

    outcome = select_reference_docs(ws, doc_id="doc-primary")
    assert outcome.status == "selected"
    selected_ids = [ref.doc_id for ref in outcome.references]
    # Both exact-anchor matches selected; ties broken by doc_id ascending.
    assert selected_ids == ["doc-design-a", "doc-design-b"]
    assert "doc-noise" not in selected_ids
    assert outcome.references[0].anchors == ["PAY-4021"]

    # Budget: only the first reference fits, the next is skipped and selection stays ordered.
    first_size = outcome.references[0].body_bytes
    tight = select_reference_docs(ws, doc_id="doc-primary", budget_bytes=first_size)
    assert [ref.doc_id for ref in tight.references] == ["doc-design-a"]
    assert {"doc_id": "doc-design-b", "reason": "budget"} in tight.skipped

    # Indexed entity without matching committed body is rejected by base-body verification.
    noise_meta_path = _doc_dir(ws, "doc-noise") / "doc.meta.json"
    noise_meta = json.loads(noise_meta_path.read_text(encoding="utf-8"))
    noise_meta["entities"] = ["PAY-4021"]
    noise_meta_path.write_text(json.dumps(noise_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run_index(ws, doc_id="doc-noise")

    verified = select_reference_docs(ws, doc_id="doc-primary")
    assert "doc-noise" not in [ref.doc_id for ref in verified.references]
    assert {"doc_id": "doc-noise", "reason": "unverified_anchor"} in verified.skipped


def test_snapshot_reference_modes_and_prepare_stage(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace(ws)
    base = tmp_path / "files"
    base.mkdir()

    _add_doc(ws, base, "doc-primary", "# Primary\n\n接口返回 PAY-4021 错误。\n")
    _add_doc(ws, base, "doc-design", "# Design\n\nPAY-4021 的设计说明。\n")
    _invoke_json(ws, ["index"])

    # 1. Auto mode: submission only marks the reference selection as pending preparation.
    auto_job = submit_job(ws, doc_id="doc-primary")
    sdir = Path(auto_job["snapshot_dir"])
    manifest = load_manifest(sdir)
    assert manifest["reference_mode"] == REFERENCE_MODE_AUTO
    assert manifest["references_prepared"] is False
    assert [i for i in manifest["inputs"] if i.get("role") == "reference"] == []
    # Unpublished pending files are never scanned as inputs.
    pending = sdir / PENDING_REFERENCE_DIR
    pending.mkdir(parents=True, exist_ok=True)
    (pending / "ref_doc-unregistered.md").write_text("# unregistered\n", encoding="utf-8")
    assert "ref_doc-unregistered" not in load_snapshot_inputs(sdir)

    # 2. Evidence committed after queueing is still picked up during the prepare stage.
    _add_doc(ws, base, "doc-late", "# Late\n\nPAY-4021 补充约束。\n")
    run_index(ws, doc_id="doc-late")

    claimed = _claim(ws)
    first = prepare_job_references(ws, job=claimed, lease_check=lambda: True)
    assert first["mode"] == REFERENCE_MODE_AUTO
    assert first["prepared"] is True
    assert "doc-late" in first["reference_doc_ids"]

    manifest = load_manifest(sdir)
    entries = [i for i in manifest["inputs"] if i.get("role") == "reference"]
    assert entries and all(e.get("base_fingerprint", "").startswith("sha256:") for e in entries)
    assert all(e["file"].startswith(PENDING_REFERENCE_DIR + "/") for e in entries)
    assert all((sdir / e["file"]).is_file() for e in entries)
    inputs_map = load_snapshot_inputs(sdir)
    assert set(e["input_id"] for e in entries) <= set(inputs_map)

    # 3. Re-claim reuses the frozen manifest, even after the index changed.
    again = prepare_job_references(ws, job=claimed, lease_check=lambda: True)
    assert again["reused"] is True
    assert again["reference_doc_ids"] == first["reference_doc_ids"]
    assert load_manifest(sdir)["inputs"] == manifest["inputs"]

    # 4. Explicit references stay frozen at submission time.
    cancel_job(ws, claimed["job_id"])
    explicit = submit_job(ws, doc_id="doc-primary", ref_doc_ids=["doc-design"], rerun=True)
    explicit_sdir = Path(explicit["snapshot_dir"])
    explicit_manifest = load_manifest(explicit_sdir)
    assert explicit_manifest["reference_mode"] == REFERENCE_MODE_EXPLICIT
    assert explicit_manifest["references_prepared"] is True
    explicit_entries = [i for i in explicit_manifest["inputs"] if i.get("role") == "reference"]
    assert [e["doc_id"] for e in explicit_entries] == ["doc-design"]
    assert explicit_entries[0]["base_fingerprint"].startswith("sha256:")
    prep = prepare_job_references(ws, job=explicit, lease_check=lambda: True)
    assert prep["mode"] == REFERENCE_MODE_EXPLICIT and prep["reused"] is True

    # 5. The Web submission path uses the same snapshot rules.
    from fastapi.testclient import TestClient

    from kb_cli.web.app import create_app

    cancel_job(ws, explicit["job_id"])
    client = TestClient(create_app(ws))
    doc_payload = client.get("/api/docs/doc-primary").json()
    web_sub = client.post(
        "/api/extraction/jobs",
        json={
            "docs": [{"doc_id": "doc-primary", "expected_revision": doc_payload["meta"]["governance"]["revision"]}],
            "profile_id": "project-knowledge",
        },
    )
    assert web_sub.status_code == 202
    web_job_id = web_sub.json()["results"][0]["job_id"]
    web_job = next(j for j in list_jobs(ws)["jobs"] if j["job_id"] == web_job_id)
    web_manifest = load_manifest(Path(web_job["snapshot_dir"]))
    assert web_manifest["reference_mode"] == REFERENCE_MODE_AUTO
    assert web_manifest["references_prepared"] is False

    # 6. Snapshots missing reference_mode or base_fingerprint are rejected (no legacy fallback).
    legacy_dir = tmp_path / "legacy-snapshot"
    (legacy_dir / "inputs").mkdir(parents=True)
    (legacy_dir / "inputs" / "primary.md").write_text("# legacy\n", encoding="utf-8")
    (legacy_dir / "inputs" / "manifest.json").write_text(
        json.dumps({"doc_id": "doc-legacy", "inputs": [{"input_id": "primary", "file": "inputs/primary.md"}]}),
        encoding="utf-8",
    )
    with pytest.raises(KBError) as exc_mode:
        prepare_job_references(
            ws,
            job={"job_id": "doc-legacy", "doc_id": "doc-legacy", "snapshot_dir": str(legacy_dir)},
            lease_check=lambda: True,
        )
    assert exc_mode.value.code == "INVALID_SNAPSHOT_MANIFEST"

    bad_ref_dir = tmp_path / "bad-ref-snapshot"
    (bad_ref_dir / "inputs").mkdir(parents=True)
    (bad_ref_dir / "inputs" / "manifest.json").write_text(
        json.dumps(
            {
                "doc_id": "doc-primary",
                "reference_mode": REFERENCE_MODE_EXPLICIT,
                "inputs": [
                    {"input_id": "primary", "file": "inputs/primary.md"},
                    {"input_id": "ref_doc-design", "doc_id": "doc-design", "role": "reference", "file": "inputs/ref_doc-design.md"},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(KBError) as exc_fp:
        cited_references(
            ws,
            bad_ref_dir,
            {"items": [{"evidences": [{"input_id": "ref_doc-design"}]}]},
        )
    assert exc_fp.value.code == "MISSING_REFERENCE_FINGERPRINT"


def test_prepare_tolerates_missing_index(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace(ws)
    base = tmp_path / "files"
    base.mkdir()
    _add_doc(ws, base, "doc-primary", "# Primary\n\n接口返回 PAY-4021 错误。\n")
    _add_doc(ws, base, "doc-design", "# Design\n\nPAY-4021 的设计说明。\n")
    _invoke_json(ws, ["index"])

    job = submit_job(ws, doc_id="doc-primary")
    sdir = Path(job["snapshot_dir"])
    index_path = index_db_file(ws)
    index_path.rename(index_path.with_suffix(".bak"))

    claimed = _claim(ws)
    res = prepare_job_references(ws, job=claimed, lease_check=lambda: True)
    assert res["prepared"] is True
    assert res["reference_doc_ids"] == []
    manifest = load_manifest(sdir)
    assert manifest["references_prepared"] is True
    assert manifest["reference_selection"]["status"] == "index_unavailable"


def test_worker_records_cited_references_and_guards_publish(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace(ws)
    base = tmp_path / "files"
    base.mkdir()

    _add_doc(ws, base, "doc-primary", "# Primary\n\n接口返回 PAY-4021 与 PAY-7000 两类错误。\n")
    _add_doc(ws, base, "doc-design-a", "# Design A\n\nPAY-4021 的接口契约与 PAY-7000 的重试约定。\n")
    _add_doc(ws, base, "doc-design-b", "# Design B\n\nPAY-4021 的空值约定。\n")
    _invoke_json(ws, ["index"])

    mock_pi = _write_mock_pi(tmp_path / "mock_pi.py")
    job = submit_job(ws, doc_id="doc-primary")
    res = process_one_job(ws, worker_id="w-refs", lease_sec=60, pi_bin=str(mock_pi))
    assert res is not None and res["status"] == "succeeded", res

    events = get_job_status(ws, job["job_id"])["events"]
    prepared_events = [ev for ev in events if ev["event_type"] == "references_prepared"]
    assert prepared_events and prepared_events[0]["payload"]["mode"] == REFERENCE_MODE_AUTO
    assert prepared_events[0]["payload"]["reference_doc_ids"] == ["doc-design-a", "doc-design-b"]

    meta = _doc_meta(ws, "doc-primary")
    last = meta["extraction"]["last_applied"]
    cited = last["references"]
    # Both related documents were frozen, but only the cited one becomes a provenance dependency.
    assert [item["doc_id"] for item in cited] == ["doc-design-a"]
    assert cited[0]["base_fingerprint"].startswith("sha256:")

    deps = _index_rows(
        ws,
        "SELECT dependent_doc_id, reference_doc_id, base_fingerprint FROM doc_reference_deps",
    )
    assert deps == [("doc-primary", "doc-design-a", cited[0]["base_fingerprint"])]
    projection = _index_rows(ws, "SELECT doc_id, base_fingerprint FROM docs_meta WHERE doc_id = 'doc-design-a'")
    assert projection and projection[0][1].startswith("sha256:")

    doc_dir = _doc_dir(ws, "doc-primary")
    doc_md = (doc_dir / "doc.md").read_text(encoding="utf-8")
    assert compute_llm_processing_state(meta, doc_md, doc_dir=doc_dir) == "current"

    # Metadata written before reference tracking stays readable under the old rules.
    legacy_meta = json.loads(json.dumps(meta))
    legacy_meta["extraction"]["last_applied"].pop("references", None)
    assert compute_llm_processing_state(legacy_meta, doc_md, doc_dir=doc_dir) == "current"

    # A reference-only extraction change does not cascade into the dependent document.
    design_meta_path = _doc_dir(ws, "doc-design-a") / "doc.meta.json"
    design_meta = json.loads(design_meta_path.read_text(encoding="utf-8"))
    design_meta["governance"]["revision"] = int(design_meta["governance"]["revision"]) + 1
    design_meta["extraction"] = {
        "last_applied": {"job_id": "enh-other", "base_fingerprint": "sha256:" + "0" * 64}
    }
    design_meta_path.write_text(json.dumps(design_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run_index(ws)
    meta = _doc_meta(ws, "doc-primary")
    assert compute_llm_processing_state(meta, doc_md, doc_dir=doc_dir) == "current"

    # A citation whose base content changed while a new job is in flight is superseded.
    before_jobs = {j["job_id"] for j in list_jobs(ws)["jobs"]}
    rerun = submit_job(ws, doc_id="doc-primary", rerun=True)
    claimed = claim_next_job(ws, worker_id="w-prep", lease_sec=60)
    assert claimed is not None and claimed["job_id"] == rerun["job_id"]
    frozen = prepare_job_references(ws, job=claimed, lease_check=lambda: True)
    assert "doc-design-a" in frozen["reference_doc_ids"]

    # Simulate a lease expiry so the job is re-claimed with its frozen reference manifest.
    conn = sqlite3.connect(str(jobs_db_path(ws)))
    try:
        conn.execute(
            "UPDATE extraction_jobs SET lease_expires_at = '2020-01-01T00:00:00Z' WHERE job_id = ?",
            (rerun["job_id"],),
        )
        conn.commit()
    finally:
        conn.close()

    design_md = _doc_dir(ws, "doc-design-a") / "doc.md"
    design_md.write_text("# Design A\n\nPAY-4021 的接口契约已调整。\n", encoding="utf-8")
    run_index(ws, doc_id="doc-design-a")

    superseded = process_one_job(ws, worker_id="w-refs-2", lease_sec=60, pi_bin=str(mock_pi))
    assert superseded is not None
    assert superseded["status"] == "superseded"
    assert superseded["reason"] == "reference_version_mismatch"
    job_state = get_job_status(ws, rerun["job_id"])
    assert job_state["status"] == "superseded"
    assert job_state["error_code"] == "REFERENCE_VERSION_CONFLICT"
    assert "doc-design-a" in (job_state["error_message"] or "")

    # Previous applied result and document body are preserved.
    preserved = _doc_meta(ws, "doc-primary")
    assert preserved["extraction"]["last_applied"]["job_id"] == job["job_id"]
    assert "接口返回 PAY-4021 与 PAY-7000" in (_doc_dir(ws, "doc-primary") / "doc.md").read_text(encoding="utf-8")
    assert {j["job_id"] for j in list_jobs(ws)["jobs"]} - before_jobs == {rerun["job_id"]}


def test_reference_staleness_refreshes_index_and_allows_resubmission(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace(ws)
    base = tmp_path / "files"
    base.mkdir()

    _add_doc(ws, base, "doc-primary", "# Primary\n\n接口返回 PAY-4021 与 PAY-7000 两类错误。\n")
    _add_doc(ws, base, "doc-design", "# Design\n\nPAY-4021 的接口契约。\n")
    _invoke_json(ws, ["index"])

    mock_pi = _write_mock_pi(tmp_path / "mock_pi.py")
    submit_job(ws, doc_id="doc-primary")
    assert process_one_job(ws, worker_id="w1", lease_sec=60, pi_bin=str(mock_pi))["status"] == "succeeded"
    revision_before = _doc_meta(ws, "doc-primary")["governance"]["revision"]
    governance_before = _doc_meta(ws, "doc-primary")["governance"]["status"]

    # Incremental update of only the reference document refreshes the dependent state.
    design_md = _doc_dir(ws, "doc-design") / "doc.md"
    design_md.write_text("# Design\n\nPAY-4021 的接口契约已变更。\n", encoding="utf-8")
    run_index(ws, doc_id="doc-design")
    assert _index_rows(ws, "SELECT llm_processing_state FROM docs_meta WHERE doc_id = 'doc-primary'") == [("stale",)]

    meta = _doc_meta(ws, "doc-primary")
    assert meta["governance"]["revision"] == revision_before
    assert meta["governance"]["status"] == governance_before
    doc_dir = _doc_dir(ws, "doc-primary")
    assert compute_llm_processing_state(meta, (doc_dir / "doc.md").read_text(encoding="utf-8"), doc_dir=doc_dir) == "stale"

    # Reference-stale documents are eligible for a normal trigger.
    resubmitted = submit_job(ws, doc_id="doc-primary", skip_if_current=True)
    assert resubmitted.get("accepted") is True

    # Deprecating a cited reference alone (single-doc reindex) still refreshes the dependent.
    design_meta_path = _doc_dir(ws, "doc-design") / "doc.meta.json"
    design_meta = json.loads(design_meta_path.read_text(encoding="utf-8"))
    design_meta["governance"]["status"] = "deprecated"
    design_meta_path.write_text(json.dumps(design_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run_index(ws, doc_id="doc-design")
    incremental_state = _index_rows(ws, "SELECT llm_processing_state FROM docs_meta WHERE doc_id = 'doc-primary'")
    assert incremental_state == [("stale",)]
    full = run_index(ws, rebuild=True)
    assert full["rebuild_state"] == "ready"
    rebuilt_state = _index_rows(ws, "SELECT llm_processing_state FROM docs_meta WHERE doc_id = 'doc-primary'")
    assert rebuilt_state == incremental_state

    # Deleting a cited reference leaves the dependent stale as well.
    shutil.rmtree(_doc_dir(ws, "doc-design"))
    run_index(ws)
    assert _index_rows(
        ws, "SELECT llm_processing_state FROM docs_meta WHERE doc_id = 'doc-primary'"
    ) == [("stale",)]


def test_merge_paths_share_reference_check(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace(ws)
    base = tmp_path / "files"
    base.mkdir()

    _add_doc(ws, base, "doc-primary", "# Primary\n\n接口返回 PAY-4021 错误。\n")
    _add_doc(ws, base, "doc-design", "# Design\n\nPAY-4021 的接口契约。\n")
    _invoke_json(ws, ["index"])
    mock_pi = _write_mock_pi(tmp_path / "mock_pi.py")

    # 1. Human body divergence: reference unchanged, so the pending candidate merges through the CLI path.
    primary_md = _doc_dir(ws, "doc-primary") / "doc.md"
    orig_primary_md = primary_md.read_text(encoding="utf-8")
    primary_md.write_text("# Primary\n\nHuman edited: 接口返回 PAY-4021 错误。\n", encoding="utf-8")
    job = submit_job(ws, doc_id="doc-primary")
    assert process_one_job(ws, worker_id="w-merge", lease_sec=60, pi_bin=str(mock_pi))["status"] == "pending_merge"
    revision = _doc_meta(ws, "doc-primary")["governance"]["revision"]
    merged = _invoke_json(
        ws,
        ["merge", "doc-primary", "--job", job["job_id"], "--expected-revision", str(revision)],
    )
    assert merged["data"]["status"] == "succeeded"
    assert [i["doc_id"] for i in _doc_meta(ws, "doc-primary")["extraction"]["last_applied"]["references"]] == [
        "doc-design"
    ]

    # 2. Web merge rejects a candidate whose cited reference changed after it was validated.
    primary_md.write_text(orig_primary_md, encoding="utf-8")
    stale_job = submit_job(ws, doc_id="doc-primary", rerun=True)
    assert process_one_job(ws, worker_id="w-merge-2", lease_sec=60, pi_bin=str(mock_pi))["status"] == "succeeded"
    primary_md.write_text("# Primary\n\nHuman edited again: 接口返回 PAY-4021 错误。\n", encoding="utf-8")
    pending = submit_job(ws, doc_id="doc-primary", rerun=True)
    assert process_one_job(ws, worker_id="w-merge-3", lease_sec=60, pi_bin=str(mock_pi))["status"] == "pending_merge"

    design_md = _doc_dir(ws, "doc-design") / "doc.md"
    design_md.write_text("# Design\n\nPAY-4021 的接口契约再次调整。\n", encoding="utf-8")
    run_index(ws, doc_id="doc-design")

    from fastapi.testclient import TestClient

    from kb_cli.web.app import create_app

    client = TestClient(create_app(ws))
    current_rev = _doc_meta(ws, "doc-primary")["governance"]["revision"]
    conflict = client.post(
        "/api/docs/doc-primary/merge",
        json={"expected_revision": current_rev, "action": "accept_candidate", "job_id": pending["job_id"]},
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "REFERENCE_VERSION_CONFLICT"
    assert get_job_status(ws, pending["job_id"])["status"] == "superseded"
    assert stale_job["job_id"] == _doc_meta(ws, "doc-primary")["extraction"]["last_applied"]["job_id"]


def test_end_to_end_code_job_auto_reference_and_reference_staleness(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace(ws)
    src = tmp_path / "code"
    src.mkdir()
    (src / "OrderService.java").write_text(
        "package p;\npublic class OrderService { public void submit() {} }\n",
        encoding="utf-8",
    )
    design_dir = tmp_path / "design"
    design_dir.mkdir()
    design_file = design_dir / "order_contract.md"
    design_file.write_text(
        "# Order Contract\n\nOrderService.java 负责下单，错误码 PAY-4021 表示余额不足。\n",
        encoding="utf-8",
    )
    registry = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "code-src",
                "source_type": "local_dir",
                "path": str(src),
                "path_mappings": [{"glob": "**/*.java", "doc_type": "code/auto"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(
        yaml.safe_dump(registry, allow_unicode=True), encoding="utf-8"
    )
    _invoke_json(ws, ["pipeline", "run", "--all"])

    code_metas = list((ws / "kb" / "docs" / "code").glob("*/*/doc.meta.json"))
    assert len(code_metas) == 1
    code_id = json.loads(code_metas[0].read_text(encoding="utf-8"))["doc_id"]

    # Queue the code job first, then commit the matching contract document.
    job = submit_job(ws, doc_id=code_id, profile_id="project-knowledge")
    design_id = _commit_doc(ws, design_file, "doc-contract", "product_doc/tech_design")
    _invoke_json(ws, ["index"])

    mock_pi = _write_mock_pi(tmp_path / "mock_pi.py")
    result = process_one_job(ws, worker_id="w-e2e", lease_sec=60, pi_bin=str(mock_pi))
    assert result is not None and result["status"] == "succeeded", result

    code_meta = _doc_meta(ws, code_id)
    assert [i["doc_id"] for i in code_meta["extraction"]["last_applied"]["references"]] == [design_id]
    # The dependency spans two different sources.
    assert code_meta["source"]["source_id"] != _doc_meta(ws, design_id)["source"]["source_id"]
    code_dir = _doc_dir(ws, code_id)
    assert (
        compute_llm_processing_state(
            code_meta, (code_dir / "doc.md").read_text(encoding="utf-8"), doc_dir=code_dir
        )
        == "current"
    )

    # Contract change without --with-llm: state becomes stale and no job is enqueued.
    jobs_before = len(list_jobs(ws)["jobs"])
    design_file.write_text(
        "# Order Contract\n\nOrderService.java 负责下单，错误码 PAY-4021 表示额度不足。\n",
        encoding="utf-8",
    )
    _commit_doc(ws, design_file, design_id, "product_doc/tech_design")
    _invoke_json(ws, ["index"])
    assert _index_rows(
        ws, f"SELECT llm_processing_state FROM docs_meta WHERE doc_id = '{code_id}'"
    ) == [("stale",)]
    assert len(list_jobs(ws)["jobs"]) == jobs_before

    # A normal trigger resubmits the reference-stale document and restores freshness.
    resubmitted = submit_job(ws, doc_id=code_id, profile_id="project-knowledge", skip_if_current=True)
    assert resubmitted.get("accepted") is True
    assert process_one_job(ws, worker_id="w-e2e-2", lease_sec=60, pi_bin=str(mock_pi))["status"] == "succeeded"
    code_meta = _doc_meta(ws, code_id)
    code_dir = _doc_dir(ws, code_id)
    assert (
        compute_llm_processing_state(
            code_meta, (code_dir / "doc.md").read_text(encoding="utf-8"), doc_dir=code_dir
        )
        == "current"
    )

    # Repeating the trigger on identical input is still deduplicated.
    repeated = submit_job(ws, doc_id=code_id, profile_id="project-knowledge", skip_if_current=True)
    assert repeated.get("accepted") is False
    assert repeated.get("reason") == "already_current"


def test_mutual_extraction_and_base_only_staleness(tmp_path: Path) -> None:
    ws = tmp_path / "ws-mutual"
    _setup_workspace(ws)
    base = tmp_path / "src"
    base.mkdir()
    _add_doc(ws, base, "doc-alpha", "# Alpha\n\nAlpha uses PAY-4021.\n")
    _add_doc(ws, base, "doc-beta", "# Beta\n\nBeta handles PAY-4021.\n")

    # Mutually link Alpha <-> Beta
    for src, dst in (("doc-alpha", "doc-beta"), ("doc-beta", "doc-alpha")):
        ddir = _doc_dir(ws, src)
        meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
        meta["relations"] = [{"type": "references", "target_doc_id": dst}]
        (ddir / "doc.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    _invoke_json(ws, ["index"])

    mock_pi = _write_mock_pi(tmp_path / "mock_pi_mutual.py")

    # 1. Extract Alpha first (Beta is not_processed yet) -> canonical 7-key last_applied
    submit_job(ws, doc_id="doc-alpha")
    res_a1 = process_one_job(ws, worker_id="w-m1", lease_sec=60, pi_bin=str(mock_pi))
    assert res_a1 is not None and res_a1["status"] == "succeeded"
    alpha_last = _doc_meta(ws, "doc-alpha")["extraction"]["last_applied"]
    assert set(alpha_last.keys()) == {
        "job_id",
        "profile_id",
        "profile_version",
        "base_fingerprint",
        "output_hash",
        "applied_at",
        "references",
    }

    # 2. Extract Beta second -> Alpha remains current (no neighbor extraction propagation)
    submit_job(ws, doc_id="doc-beta")
    res_b1 = process_one_job(ws, worker_id="w-m2", lease_sec=60, pi_bin=str(mock_pi))
    assert res_b1 is not None and res_b1["status"] == "succeeded"

    alpha_dir = _doc_dir(ws, "doc-alpha")
    assert compute_llm_processing_state(
        _doc_meta(ws, "doc-alpha"),
        (alpha_dir / "doc.md").read_text(encoding="utf-8"),
        doc_dir=alpha_dir,
    ) == "current"
    assert _index_rows(ws, "SELECT llm_processing_state FROM docs_meta WHERE doc_id = 'doc-alpha'") == [("current",)]

    # 3. Re-extract Alpha -> Alpha's snapshot freezes ONLY Beta's base doc.md (no extraction.md)
    job_a2 = submit_job(ws, doc_id="doc-alpha", rerun=True)
    res_a2 = process_one_job(ws, worker_id="w-m3", lease_sec=60, pi_bin=str(mock_pi))
    assert res_a2 is not None and res_a2["status"] == "succeeded"
    ref_beta_file = Path(job_a2["snapshot_dir"]) / PENDING_REFERENCE_DIR / "ref_doc-beta.md"
    assert ref_beta_file.is_file()
    assert "Agent 知识提炼" not in ref_beta_file.read_text(encoding="utf-8")
    assert "Beta handles PAY-4021." in ref_beta_file.read_text(encoding="utf-8")

    # 4. Updating Beta's base doc.md marks Alpha stale
    _add_doc(ws, base, "doc-beta", "# Beta\n\nBeta handles PAY-4021 v2.\n")
    run_index(ws, doc_id="doc-beta")
    assert _index_rows(ws, "SELECT llm_processing_state FROM docs_meta WHERE doc_id = 'doc-alpha'") == [("stale",)]


def test_unreferenced_relations_and_missing_canonical_keys_staleness(tmp_path: Path) -> None:
    """Unreferenced relations do not trigger staleness; missing canonical keys mark stale."""
    from kb_cli.core.extraction.state import applied_references_stale

    ws = tmp_path / "ws"
    init_workspace(ws)
    a_dir = ws / "kb" / "docs" / "product_doc" / "tech_design" / "doc-a"
    b_dir = ws / "kb" / "docs" / "product_doc" / "tech_design" / "doc-b"
    a_dir.mkdir(parents=True)
    b_dir.mkdir(parents=True)

    (b_dir / "doc.md").write_text("# B\n", encoding="utf-8")
    (b_dir / "doc.meta.json").write_text(
        json.dumps({"doc_id": "doc-b", "category": "product_doc", "scenario": "tech_design", "source": {"content_hash": "sha256:b"}}),
        encoding="utf-8",
    )

    meta = {
        "doc_id": "doc-a",
        "category": "product_doc",
        "scenario": "tech_design",
        "source": {"content_hash": "sha256:a"},
        "governance": {"revision": 1},
        "relations": [{"type": "references", "target_doc_id": "doc-b"}],
        "extraction": {"last_applied": {"applied_at": "2026-01-01T00:00:00Z", "base_content_hash": "sha256:a", "base_revision": 1}},
    }
    (a_dir / "doc.md").write_text("# A\n", encoding="utf-8")
    (a_dir / "doc.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    assert applied_references_stale(meta, a_dir) is False
    # Missing canonical base_fingerprint / output_hash -> stale (no legacy 3-tier fallback).
    assert compute_llm_processing_state(meta, "# A\n", extraction_md="## Ext\n", doc_dir=a_dir) == "stale"


def test_post_commit_index_failure_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Index failure after commit recovers via last_applied.job_id without re-running Agent or bumping revision."""
    from kb_cli.core.extraction import publication as pub_mod

    ws = tmp_path / "ws-recover"
    _setup_workspace(ws)
    base = tmp_path / "src"
    base.mkdir()
    _add_doc(ws, base, "doc-rec", "# Rec\n\nPAY-4021 recovery test.\n")
    _invoke_json(ws, ["index"])

    mock_pi = _write_mock_pi(tmp_path / "mock_pi_rec.py")
    job = submit_job(ws, doc_id="doc-rec")

    real_run_index = pub_mod.run_index
    calls = {"n": 0}

    def _flaky_index(root: Path, *, doc_id: str | None = None, rebuild: bool = False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated index lock failure")
        return real_run_index(root, doc_id=doc_id, rebuild=rebuild)

    monkeypatch.setattr(pub_mod, "run_index", _flaky_index)
    res1 = process_one_job(ws, worker_id="w-r1", lease_sec=60, pi_bin=str(mock_pi))
    assert res1 is not None and res1["status"] == "queued" and res1["phase"] == "index"

    rev_after_commit = _doc_meta(ws, "doc-rec")["governance"]["revision"]

    # Remove mock_pi so any Agent invocation would fail, make job immediately available, and recover.
    mock_pi.unlink()
    conn = sqlite3.connect(str(jobs_db_path(ws)))
    try:
        conn.execute("UPDATE extraction_jobs SET available_at = '2000-01-01T00:00:00Z' WHERE job_id = ?", (job["job_id"],))
        conn.commit()
    finally:
        conn.close()
    res2 = process_one_job(ws, worker_id="w-r2", lease_sec=60, pi_bin=str(mock_pi))
    assert res2 is not None and res2["status"] == "succeeded"
    assert _doc_meta(ws, "doc-rec")["governance"]["revision"] == rev_after_commit
    assert get_job_status(ws, job["job_id"])["status"] == "succeeded"


def _index_rows(ws: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(str(index_db_file(ws)))
    try:
        return [tuple(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def test_four_tier_selection_mentions_exclusion_and_degradation(tmp_path: Path) -> None:
    ws = tmp_path / "ws-tiers"
    _setup_workspace(ws)
    base = tmp_path / "src"
    base.mkdir()

    _add_doc(ws, base, "doc-primary", "# Primary\n\nPAY-1001 PAY-2002\n")
    _add_doc(ws, base, "doc-tier1", "# Tier1\n\nMetadata linked doc.\n")
    _add_doc(ws, base, "doc-tier3", "# Tier3\n\nExtraction linked doc.\n")
    _add_doc(ws, base, "doc-tier4-two", "# Tier4 Two\n\nMentions PAY-1001 and PAY-2002.\n")
    _add_doc(ws, base, "doc-tier4-one", "# Tier4 One\n\nMentions PAY-1001.\n")
    _add_doc(ws, base, "doc-excluded-mention", "# Excluded Mention\n\nMentions PAY-1001.\n")
    _add_doc(ws, base, "doc-lonely", "# Lonely\n\nNothing matches.\n")

    # Add metadata relation to doc-tier1, entities to primary & tier4 docs
    p_meta_path = _doc_dir(ws, "doc-primary") / "doc.meta.json"
    p_meta = json.loads(p_meta_path.read_text(encoding="utf-8"))
    p_meta["relations"] = [{"type": "references", "target_doc_id": "doc-tier1"}]
    p_meta["entities"] = ["PAY-1001", "PAY-2002"]
    p_meta_path.write_text(json.dumps(p_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    for did, ents in (
        ("doc-tier4-two", ["PAY-1001", "PAY-2002"]),
        ("doc-tier4-one", ["PAY-1001"]),
        ("doc-excluded-mention", ["PAY-1001"]),
    ):
        mpath = _doc_dir(ws, did) / "doc.meta.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["entities"] = ents
        mpath.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")

    _invoke_json(ws, ["index"])

    # Inject a Tier 3 extraction edge to doc-tier3 and an excluded mentions edge for doc-excluded-mention
    conn = sqlite3.connect(str(index_db_file(ws)))
    try:
        conn.execute(
            """
            INSERT INTO graph_edges(edge_id, source_node_id, predicate, target_node_id, resolution_state, review_state, effective_state, origins_json, edge_json)
            VALUES ('e-ext-1', 'doc:doc-primary', 'references', 'doc:doc-tier3', 'resolved', 'draft', 'active', '["extraction"]', '{}')
            """
        )
        conn.execute(
            """
            INSERT INTO graph_edges(edge_id, source_node_id, predicate, target_node_id, resolution_state, review_state, effective_state, origins_json, edge_json)
            VALUES ('e-ment-excl', 'doc:doc-excluded-mention', 'mentions', 'entity:error_code:s1:PAY-1001', 'resolved', 'rejected', 'excluded', '["metadata_entity"]', '{}')
            """
        )
        conn.commit()
    finally:
        conn.close()

    outcome = select_reference_docs(ws, doc_id="doc-primary")
    assert outcome.status == "selected"
    assert [r.doc_id for r in outcome.references] == [
        "doc-tier1",
        "doc-tier3",
        "doc-tier4-two",
        "doc-tier4-one",
    ]
    assert [r.priority for r in outcome.references] == [1, 3, 4, 4]
    assert outcome.references[2].anchors == ["PAY-1001", "PAY-2002"]

    # Ready graph with zero matches -> no_match
    lonely = select_reference_docs(ws, doc_id="doc-lonely")
    assert lonely.status == "no_match"

    # Pending graph projection -> index_unavailable
    conn = sqlite3.connect(str(index_db_file(ws)))
    try:
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES('graph_projection_state', 'pending')")
        conn.commit()
    finally:
        conn.close()
    pending_out = select_reference_docs(ws, doc_id="doc-primary")
    assert pending_out.status == "index_unavailable"

    # Restore ready state, corrupt kb/edge-reviews.json -> index_unavailable
    conn = sqlite3.connect(str(index_db_file(ws)))
    try:
        conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES('graph_projection_state', 'ready')")
        conn.commit()
    finally:
        conn.close()
    (ws / "kb" / "edge-reviews.json").write_text("{corrupt", encoding="utf-8")
    corrupt_out = select_reference_docs(ws, doc_id="doc-primary")
    assert corrupt_out.status == "index_unavailable"
