"""Tests for Tasks 2.1–2.4: sync, redaction, normalize, meta, human-lock, merge, and review."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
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


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "phase1@example.com")
    _git(repo_dir, "config", "user.name", "Phase1 Tester")



def test_task_1_1_sync_ref_snapshot_and_full_rescan(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "ServiceA.java").write_text(
        "package p;\npublic class ServiceA { public void v1() {} }\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v1.0.0")
    _git(repo, "tag", "v1.0.0")
    v1_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "ServiceA.java").write_text(
        "package p;\npublic class ServiceA { public void v2() {} }\n",
        encoding="utf-8",
    )
    (repo / "src" / "ServiceB.java").write_text(
        "package p;\npublic class ServiceB { public void run() {} }\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main v2")
    main_sha = _git(repo, "rev-parse", "HEAD")

    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "core-git",
                "source_type": "git",
                "url": str(repo),
                "branch": "main",
                "path_mappings": [
                    {"glob": "src/**/*.java", "category": "code", "scenario": "java"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")

    # Initial pipeline run on main
    p1 = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert p1.exit_code == 0, p1.output

    state_before = json.loads((ws / "kb" / "sources" / "sync-state.json").read_text(encoding="utf-8"))
    assert state_before["sources"]["core-git"]["fetched_commit_sha"] == main_sha
    assert state_before["sources"]["core-git"]["processed_commit_sha"] == main_sha

    # Sync --ref v1.0.0 (read-only snapshot)
    s_ref = runner.invoke(app, ["--root", str(ws), "sync", "--repo", "core-git", "--ref", "v1.0.0", "--json"])
    assert s_ref.exit_code == 0, s_ref.output
    s_ref_data = json.loads(s_ref.output)["data"]["sources"][0]
    assert s_ref_data["ref"] == "v1.0.0"
    assert s_ref_data["snapshot_sha"] == v1_sha
    assert s_ref_data["queued"] == 1

    # Watermarks for default branch must NOT be modified
    state_after = json.loads((ws / "kb" / "sources" / "sync-state.json").read_text(encoding="utf-8"))
    assert state_after["sources"]["core-git"]["fetched_commit_sha"] == main_sha
    assert state_after["sources"]["core-git"]["processed_commit_sha"] == main_sha
    snap_file = Path(state_after["sources"]["core-git"]["ref_snapshots"]["v1.0.0"]["files"]["core-git:src/ServiceA.java"]["raw_path"])
    assert "v1()" in snap_file.read_text(encoding="utf-8")

    # Sync --full rescans all files on main
    s_full = runner.invoke(app, ["--root", str(ws), "sync", "--repo", "core-git", "--full", "--json"])
    assert s_full.exit_code == 0, s_full.output
    assert json.loads(s_full.output)["data"]["total_queued"] == 2



def test_task_1_2_git_rename_preserves_doc_id_and_curated(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "OldService.java").write_text(
        "package p;\npublic class OldService { public void ping() {} }\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add OldService")

    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "core-git",
                "source_type": "git",
                "url": str(repo),
                "branch": "main",
                "path_mappings": [
                    {"glob": "src/**/*.java", "category": "code", "scenario": "java"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")

    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0
    meta_files = list((ws / "kb" / "docs" / "code" / "java").glob("*/doc.meta.json"))
    assert len(meta_files) == 1
    meta_path = meta_files[0]
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    orig_doc_id = meta["doc_id"]
    meta["curated"] = {"notes": "重要人工备注", "extra_tags": ["vip"], "reviewer": "alice"}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # Rename in git
    _git(repo, "mv", "src/OldService.java", "src/NewService.java")
    _git(repo, "commit", "-m", "rename to NewService")

    s_res = runner.invoke(app, ["--root", str(ws), "sync", "--repo", "core-git", "--json"])
    assert s_res.exit_code == 0, s_res.output
    assert json.loads(s_res.output)["data"]["sources"][0]["renamed"] == 1

    updated_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert updated_meta["doc_id"] == orig_doc_id
    assert updated_meta["curated"]["notes"] == "重要人工备注"
    assert updated_meta["curated"]["extra_tags"] == ["vip"]
    assert updated_meta["source"]["git"]["file_path"] == "src/NewService.java"
    assert updated_meta["source"]["source_key"] == "core-git:src/NewService.java"
    assert updated_meta["governance"]["status"] != "deprecated"

    # Full pipeline after rename still keeps doc_id & curated
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0
    final_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert final_meta["doc_id"] == orig_doc_id
    assert final_meta["curated"]["notes"] == "重要人工备注"



def test_task_1_3_nongit_normalization_and_conflict_policy(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    docs_dir = ws / "kb" / "sources" / "files" / "api"
    docs_dir.mkdir(parents=True)
    f1 = docs_dir / "online_pay_v1.2.md"
    f2 = docs_dir / "online_pay_v1.3.md"
    f1.write_text("# 联机支付接口\n\n## 1. 说明\n\nV1.2 内容。\n", encoding="utf-8")
    time.sleep(0.02)
    f2.write_text("# 联机支付接口\n\n## 1. 说明\n\nV1.3 内容。\n", encoding="utf-8")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "local-api",
                "source_type": "local_dir",
                "path": "kb/sources/files/api",
                "path_mappings": [
                    {"glob": "**/*", "category": "product_doc", "scenario": "online_api"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")

    # Default policy = error -> must abort with SOURCE_KEY_CONFLICT
    res_err = runner.invoke(app, ["--root", str(ws), "sync", "--all", "--json"])
    assert res_err.exit_code != 0
    payload = json.loads(res_err.output)
    assert payload["errors"][0]["code"] == "SOURCE_KEY_CONFLICT"

    # Switch policy to latest_mtime -> succeeds with warning and selects newer file
    tax_path = ws / "rules" / "taxonomy.yaml"
    tax = yaml.safe_load(tax_path.read_text(encoding="utf-8"))
    tax["source_key_conflict_policy"] = "latest_mtime"
    tax_path.write_text(yaml.safe_dump(tax, allow_unicode=True), encoding="utf-8")

    res_ok = runner.invoke(app, ["--root", str(ws), "sync", "--all", "--json"])
    assert res_ok.exit_code == 0, res_ok.output
    data = json.loads(res_ok.output)["data"]
    assert data["total_queued"] == 1
    assert len(data["warnings"]) == 1
    state = json.loads((ws / "kb" / "sources" / "sync-state.json").read_text(encoding="utf-8"))
    item = state["sources"]["local-api"]["files"]["local-api:online_pay.md"]
    assert item["rel_path"] == "online_pay_v1.3.md"



def test_task_1_4_update_archive_and_human_lock(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    docs_dir = ws / "kb" / "sources" / "files" / "api"
    docs_dir.mkdir(parents=True)
    v1 = docs_dir / "pay_v1.md"
    v1.write_text("# 支付接口\n\n## 1. 概述\n\n版本一内容。\n", encoding="utf-8")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "local-api",
                "source_type": "local_dir",
                "path": "kb/sources/files/api",
                "path_mappings": [
                    {"glob": "**/*", "category": "product_doc", "scenario": "online_api"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    meta_files = list((ws / "kb" / "docs" / "product_doc" / "online_api").glob("*/doc.meta.json"))
    assert len(meta_files) == 1
    doc_id = meta_files[0].parent.name

    # Add curated notes
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    meta["curated"] = {"notes": "保留的人工说明"}
    meta_files[0].write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # Explicit update (unlocked)
    v2 = tmp_path / "pay_v2.md"
    v2.write_text("# 支付接口\n\n## 1. 概述\n\n版本二内容。\n", encoding="utf-8")
    u1 = runner.invoke(app, ["--root", str(ws), "update", doc_id, "--file", str(v2), "--json"])
    assert u1.exit_code == 0, u1.output
    archived = list((ws / "kb" / "sources" / "archive" / doc_id).glob("*_pay_v1.md"))
    assert len(archived) == 1
    assert "版本二内容" in (meta_files[0].parent / "doc.md").read_text(encoding="utf-8")

    # Human body edit diverges from machine_body_hash, then update without --force -> exit code 3 + .proposed
    assert runner.invoke(app, ["--root", str(ws), "review", doc_id, "--status", "published"]).exit_code == 0
    (meta_files[0].parent / "doc.md").write_text("# 支付接口\n\n## 1. 概述\n\n人工修订内容。\n", encoding="utf-8")
    v3 = tmp_path / "pay_v3.md"
    v3.write_text("# 支付接口\n\n## 1. 概述\n\n版本三内容。\n", encoding="utf-8")
    u2 = runner.invoke(app, ["--root", str(ws), "update", doc_id, "--file", str(v3), "--json"])
    assert u2.exit_code == 3, u2.output
    assert json.loads(u2.output)["errors"][0]["code"] == "HUMAN_LOCK_CONFLICT"
    assert (meta_files[0].parent / "doc.md.proposed").is_file()
    assert "人工修订内容" in (meta_files[0].parent / "doc.md").read_text(encoding="utf-8")

    # Update with --force -> overwrites doc.md while preserving curated
    u3 = runner.invoke(app, ["--root", str(ws), "update", doc_id, "--file", str(v3), "--force", "--json"])
    assert u3.exit_code == 0, u3.output
    assert "版本三内容" in (meta_files[0].parent / "doc.md").read_text(encoding="utf-8")
    final_meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    assert final_meta["curated"]["notes"] == "保留的人工说明"



def test_task_1_5_contracts_custom_taxonomy_ingest_type_pipeline_version_and_migration(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])

    # Add custom category/scenario with multi-format parsers routing
    tax_path = ws / "rules" / "taxonomy.yaml"
    tax = yaml.safe_load(tax_path.read_text(encoding="utf-8"))
    tax["categories"]["custom_domain"] = {
        "label": "自定义域",
        "scenarios": {
            "mixed_code": {
                "label": "混合代码",
                "parsers": [
                    {"formats": [".java"], "parser": "code_java"},
                    {"formats": [".sql"], "parser": "code_sql"},
                ],
                "template": "templates/doc_code.md",
                "codegraph_enabled": True,
            }
        },
    }
    tax_path.write_text(yaml.safe_dump(tax, allow_unicode=True), encoding="utf-8")

    sample_java = tmp_path / "CustomHandler.java"
    sample_java.write_text("package c;\npublic class CustomHandler { public void handle() {} }\n", encoding="utf-8")

    ing = runner.invoke(
        app,
        ["--root", str(ws), "ingest", "--path", str(sample_java), "--type", "custom_domain/mixed_code", "--json"],
    )
    assert ing.exit_code == 0, ing.output
    did = json.loads(ing.output)["data"]["doc_ids"][0]
    ing_payload = json.loads((ws / "kb" / "sources" / "staging" / did / "ingested.json").read_text(encoding="utf-8"))
    assert ing_payload["parser_name"] == "code_java"
    pver1 = ing_payload["pipeline_version"]
    assert "+" in pver1

    assert runner.invoke(app, ["--root", str(ws), "normalize", "--doc", did]).exit_code == 0
    assert runner.invoke(app, ["--root", str(ws), "meta", "--doc", did]).exit_code == 0
    assert runner.invoke(app, ["--root", str(ws), "validate", "--doc", did, "--strict"]).exit_code == 0

    # Create a legacy index.sqlite without llm_processing_state and test transactional migration + backfill
    db_path = ws / "kb" / "index" / "index.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE docs_meta (
            doc_id TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            scenario TEXT NOT NULL,
            summary TEXT NOT NULL,
            tags_json TEXT NOT NULL DEFAULT '[]',
            entities_json TEXT NOT NULL DEFAULT '[]',
            owner TEXT,
            status TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            update_state TEXT NOT NULL DEFAULT 'synced',
            source_id TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_key TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            curated_notes TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    idx_res = runner.invoke(app, ["--root", str(ws), "index", "--json"])
    assert idx_res.exit_code == 0, idx_res.output

    conn = sqlite3.connect(str(db_path))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(docs_meta)").fetchall()}
    assert "llm_processing_state" in cols
    row = conn.execute("SELECT llm_processing_state FROM docs_meta WHERE doc_id = ?", (did,)).fetchone()
    assert row[0] == "not_processed"
    conn.close()

    # Change template -> pipeline_version changes
    tpl_path = ws / "rules" / "templates" / "doc_code.md"
    tpl_path.write_text(tpl_path.read_text(encoding="utf-8") + "\n<!-- rule v2 -->\n", encoding="utf-8")
    ing2 = runner.invoke(
        app,
        ["--root", str(ws), "ingest", "--path", str(sample_java), "--type", "custom_domain/mixed_code", "--json"],
    )
    assert ing2.exit_code == 0, ing2.output
    ing_payload2 = json.loads((ws / "kb" / "sources" / "staging" / did / "ingested.json").read_text(encoding="utf-8"))
    assert ing_payload2["pipeline_version"] != pver1



def test_chunked_validation_report_aggregation(tmp_path: Path) -> None:
    ws = tmp_path / "ws-chunk-val"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0

    # Force chunk_size=1 so multi-doc run uses chunked execution
    cfg_path = ws / "kb-cli.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg.setdefault("pipeline", {})["chunk_size"] = 1
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    docs_dir = ws / "kb" / "sources" / "files" / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "a.md").write_text("# Doc A\n\n## 1. Overview\n\nValid doc A.\n", encoding="utf-8")
    (docs_dir / "b.md").write_text("# Doc B\n\n## 1. Overview\n\nValid doc B.\n", encoding="utf-8")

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

    res = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert res.exit_code == 0, res.output
    val = json.loads(res.output)["data"]["validate"]
    assert val["checked_docs"] >= 2
    assert val["passed"] is True
    assert val["violation_count"] == 0
    assert val["violations"] == []

