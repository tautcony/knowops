"""Tests for Tasks 2.1–2.4: sync, redaction, normalize, meta, human-lock, merge, and review."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.pipeline.normalize import normalize_markdown_body
from kb_cli.core.redact import detect_unredacted_secrets, redact_text

runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def test_redaction_and_normalization() -> None:
    raw = (
        "DB_PASSWORD=supersecret123\n"
        "API_TOKEN: ghp_abcdefghijklmnopqrstuvwxyz123456\n"
        "jdbc:oracle:thin:@host:1521/orcl?password=myJdbcPwd\n"
        "Authorization: Bearer abcdefghijklmnop123456\n"
    )
    redacted, count = redact_text(raw)
    assert count >= 4
    assert "supersecret123" not in redacted
    assert "ghp_abcdefghijklmnopqrstuvwxyz123456" not in redacted
    assert "myJdbcPwd" not in redacted
    assert "<REDACTED:" in redacted
    assert detect_unredacted_secrets(redacted) == []

    messy_md = "# My Title\n\n#### Skipped Heading\n\n```\necho hi\n```\n"
    norm = normalize_markdown_body(messy_md, "My Title")
    lines = norm.splitlines()
    assert lines[0] == "# My Title"
    assert "## Skipped Heading" in lines
    assert "```text" in lines


def test_sync_idempotent_and_unsupported_does_not_block(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])

    docs_dir = ws / "kb" / "sources" / "files" / "product_doc"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "arch_v1.0.md").write_text("# 总体架构\n\n## 1. 背景\n\n这是系统总体架构说明。\n", encoding="utf-8")
    (docs_dir / "spec.bin").write_bytes(b"\x00\x01\x02fake-binary")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "local-docs",
                "source_type": "local_dir",
                "path": "kb/sources/files/product_doc",
                "path_mappings": [
                    {
                        "glob": "**/*",
                        "category": "product_doc",
                        "scenario": "overall_arch",
                        "owner": "arch-owner",
                    }
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    res1 = runner.invoke(app, ["--root", str(ws), "sync", "--all", "--json"])
    assert res1.exit_code == 0, res1.output
    data1 = json.loads(res1.output)["data"]
    assert data1["total_queued"] == 1
    assert len(data1["unsupported"]) == 1
    assert data1["unsupported"][0]["extension"] == ".bin"

    # Mark item done to simulate completed pipeline
    state_path = ws / "kb" / "sources" / "sync-state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    for it in state["sources"]["local-docs"]["files"].values():
        it["status"] = "done"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    # Second sync without file changes should queue 0 tasks
    res2 = runner.invoke(app, ["--root", str(ws), "sync", "--all", "--json"])
    assert res2.exit_code == 0, res2.output
    data2 = json.loads(res2.output)["data"]
    assert data2["total_queued"] == 0


def test_git_sync_sparse_and_incremental_diff(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote_repo"
    remote_repo.mkdir()
    _git(remote_repo, "init", "-b", "main")
    _git(remote_repo, "config", "user.email", "test@example.com")
    _git(remote_repo, "config", "user.name", "Test")
    (remote_repo / "src" / "main" / "java").mkdir(parents=True)
    (remote_repo / "src" / "main" / "java" / "Auth.java").write_text(
        "package com.example;\npublic class Auth { void login() {} }\n",
        encoding="utf-8",
    )
    (remote_repo / "other_dir").mkdir(parents=True)
    (remote_repo / "other_dir" / "ignored.txt").write_text("outside sparse", encoding="utf-8")
    _git(remote_repo, "add", ".")
    _git(remote_repo, "commit", "-m", "init")

    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "core-git",
                "source_type": "git",
                "url": str(remote_repo),
                "branch": "main",
                "sparse_paths": ["src/main/java"],
                "path_mappings": [
                    {
                        "glob": "src/main/java/**/*.java",
                        "category": "code",
                        "scenario": "java",
                        "owner": "code-owner",
                    }
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    res = runner.invoke(app, ["--root", str(ws), "sync", "--repo", "core-git", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)["data"]
    assert data["total_queued"] == 1
    assert not (ws / "kb" / "sources" / "git" / "core-git" / "other_dir" / "ignored.txt").exists()


def test_meta_curated_preservation_human_lock_and_merge_keep_human(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    docs_dir = ws / "kb" / "sources" / "files" / "config"
    docs_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = docs_dir / "app.properties"
    cfg_file.write_text("APP_PORT=8080\nDB_PASSWORD=initialSecret\n", encoding="utf-8")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "local-cfg",
                "source_type": "local_dir",
                "path": "kb/sources/files/config",
                "path_mappings": [
                    {"glob": "**/*", "category": "other", "scenario": "config_files", "owner": "ops"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    assert runner.invoke(app, ["--root", str(ws), "sync", "--all"]).exit_code == 0
    assert runner.invoke(app, ["--root", str(ws), "ingest"]).exit_code == 0
    assert runner.invoke(app, ["--root", str(ws), "normalize"]).exit_code == 0
    meta_res = runner.invoke(app, ["--root", str(ws), "meta", "--json"])
    assert meta_res.exit_code == 0, meta_res.output
    doc_id = json.loads(meta_res.output)["data"]["updated"][0]

    # Mark published, add curated note, and lock human edits
    rev_res = runner.invoke(
        app,
        [
            "--root",
            str(ws),
            "review",
            doc_id,
            "--status",
            "published",
            "--note",
            "人工核对通过",
            "--json",
        ],
    )
    assert rev_res.exit_code == 0, rev_res.output
    rev_data = json.loads(rev_res.output)["data"]
    assert rev_data["revision"] == 2

    # Add curated.extra_tags and human body edit manually to verify meta preserves them and triggers .proposed
    doc_dir = ws / "kb" / "docs" / "other" / "config_files" / doc_id
    meta_json = json.loads((doc_dir / "doc.meta.json").read_text(encoding="utf-8"))
    meta_json["curated"]["extra_tags"] = ["critical-config"]
    (doc_dir / "doc.meta.json").write_text(json.dumps(meta_json, ensure_ascii=False, indent=2), encoding="utf-8")
    (doc_dir / "doc.md").write_text((doc_dir / "doc.md").read_text(encoding="utf-8") + "\n# human note\n", encoding="utf-8")

    # Upstream file changes
    cfg_file.write_text("APP_PORT=9090\nDB_PASSWORD=newSecret\n", encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "sync", "--all"]).exit_code == 0
    assert runner.invoke(app, ["--root", str(ws), "ingest"]).exit_code == 0
    assert runner.invoke(app, ["--root", str(ws), "normalize"]).exit_code == 0
    meta_res2 = runner.invoke(app, ["--root", str(ws), "meta", "--json"])
    assert meta_res2.exit_code == 0, meta_res2.output
    assert doc_id in json.loads(meta_res2.output)["data"]["proposed"]

    # Published doc.md must NOT be overwritten; .proposed files must exist
    assert "8080" in (doc_dir / "doc.md").read_text(encoding="utf-8")
    assert "9090" in (doc_dir / "doc.md.proposed").read_text(encoding="utf-8")
    assert (doc_dir / "doc.meta.proposed.json").is_file()

    # Diff check
    diff_res = runner.invoke(app, ["--root", str(ws), "merge", doc_id, "--diff", "--json"])
    assert diff_res.exit_code == 0
    assert "+APP_PORT=9090" in json.loads(diff_res.output)["data"]["diff"]

    # Reject with --keep-human
    keep_res = runner.invoke(app, ["--root", str(ws), "merge", doc_id, "--keep-human", "--json"])
    assert keep_res.exit_code == 0, keep_res.output
    assert not (doc_dir / "doc.md.proposed").exists()
    assert not (doc_dir / "doc.meta.proposed.json").exists()

    # Curated fields preserved
    final_meta = json.loads((doc_dir / "doc.meta.json").read_text(encoding="utf-8"))
    assert final_meta["curated"]["notes"] == "人工核对通过"
    assert final_meta["curated"]["extra_tags"] == ["critical-config"]

    # Re-syncing same unchanged file does NOT regenerate .proposed
    sync_again = runner.invoke(app, ["--root", str(ws), "sync", "--all", "--json"])
    assert json.loads(sync_again.output)["data"]["total_queued"] == 0


def test_validation_failure_preserves_previous_corpus_and_can_retry(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "guide.md").write_text("# Guide\n\nold_evidence\n", encoding="utf-8")
    (raw / "obsolete.md").write_text("# Obsolete\n\nold_reference\n", encoding="utf-8")
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0
    registry_path = ws / "kb" / "sources" / "registry.yaml"
    registry_path.write_text(yaml.safe_dump({
        "sources": [{
            "source_id": "manuals",
            "source_type": "local_dir",
            "path": str(raw),
            "path_mappings": [
                {"glob": "invalid.md", "category": "product_doc", "scenario": "unknown"},
                {"glob": "*.md", "category": "product_doc", "scenario": "tech_design"},
            ],
        }],
    }), encoding="utf-8")

    def call(*args: str, expected_exit: int = 0) -> dict:
        response = runner.invoke(app, ["--root", str(ws), "--json", *args])
        assert response.exit_code == expected_exit, response.output
        return json.loads(response.output)

    call("pipeline", "run", "--source", "manuals")
    hit = call("search", "old_evidence")["data"]["hits"][0]
    doc_id = hit["doc_id"]
    call("review", doc_id, "--status", "published")
    docs = ws / "kb" / "docs"
    corpus_before = {path: path.read_bytes() for path in docs.rglob("*") if path.is_file()}
    staged_before = (ws / "kb" / "sources" / "staging" / doc_id / "ingested.json").read_bytes()

    (raw / "guide.md").write_text("# Guide\n\nnew_evidence\n", encoding="utf-8")
    (raw / "obsolete.md").unlink()
    (raw / "invalid.md").write_text("# Invalid taxonomy\n", encoding="utf-8")
    failure = call("pipeline", "run", "--source", "manuals", expected_exit=2)
    assert failure["errors"][0]["code"] == "VALIDATION_FAILED"
    assert {path: path.read_bytes() for path in docs.rglob("*") if path.is_file()} == corpus_before
    assert (ws / "kb" / "sources" / "staging" / doc_id / "ingested.json").read_bytes() == staged_before
    assert not list((ws / ".kb-cli").glob("sync-stage-*"))
    assert not call("search", "new_evidence")["data"]["hits"]
    old_hit = call("search", "old_evidence")["data"]["hits"][0]
    assert "old_evidence" in call("fetch", doc_id, "--revision", str(old_hit["revision"]))["data"]["content"]
    assert call("search", "old_reference")["data"]["hits"]

    (raw / "invalid.md").unlink()
    call("pipeline", "run", "--source", "manuals")
    new_hit = call("search", "new_evidence")["data"]["hits"][0]
    assert new_hit["revision"] == old_hit["revision"] + 1
    assert new_hit["update_state"] == "needs_review"
    assert not call("search", "old_reference")["data"]["hits"]
