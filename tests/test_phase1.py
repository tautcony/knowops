"""Comprehensive tests for Phase 1 tasks 1.1–2.2."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import yaml
from typer.testing import CliRunner

from kb_cli.cli import app

runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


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


def test_task_2_1_cross_language_codegraph_resolution(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])

    sh_dir = ws / "kb" / "sources" / "files" / "shell"
    java_dir = ws / "kb" / "sources" / "files" / "java"
    db_dir = ws / "kb" / "sources" / "files" / "db"
    sh_dir.mkdir(parents=True)
    java_dir.mkdir(parents=True)
    db_dir.mkdir(parents=True)

    (sh_dir / "run_daily.sh").write_text(
        """#!/bin/bash
java -cp app.jar com.example.BatchRunner
sqlplus user/pass@db <<EOF
@init.sql
EXEC PKG_BATCH_SETTLE.RUN_DAILY();
EOF
""",
        encoding="utf-8",
    )
    (java_dir / "BatchRunner.java").write_text(
        """package com.example;
public class BatchRunner {
    public void execute(Connection conn) {
        conn.prepareCall("{call PKG_BATCH_SETTLE.RUN_DAILY(?)}");
        jdbc.query("SELECT id FROM T_ORDERS WHERE status = 'NEW'");
    }
}
""",
        encoding="utf-8",
    )
    (db_dir / "pkg_settle.pkg").write_text(
        """CREATE OR REPLACE PACKAGE BODY PKG_BATCH_SETTLE AS
  PROCEDURE RUN_DAILY(p_date IN DATE) IS
  BEGIN
    INSERT INTO T_BATCH_RES SELECT * FROM T_ORDERS;
  END RUN_DAILY;
END PKG_BATCH_SETTLE;
""",
        encoding="utf-8",
    )
    (db_dir / "init.sql").write_text(
        "CREATE TABLE T_ORDERS (id INT, status VARCHAR(20));\n",
        encoding="utf-8",
    )

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "repo-shell",
                "source_type": "local_dir",
                "path": "kb/sources/files/shell",
                "path_mappings": [{"glob": "**/*.sh", "category": "code", "scenario": "shell"}],
            },
            {
                "source_id": "repo-java",
                "source_type": "local_dir",
                "path": "kb/sources/files/java",
                "path_mappings": [{"glob": "**/*.java", "category": "code", "scenario": "java"}],
            },
            {
                "source_id": "repo-db",
                "source_type": "local_dir",
                "path": "kb/sources/files/db",
                "path_mappings": [
                    {"glob": "**/*.pkg", "category": "code", "scenario": "db_pkg_prc"},
                    {"glob": "**/*.sql", "category": "code", "scenario": "sql"},
                ],
            },
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    p = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert p.exit_code == 0, p.output

    # Query callers of PKG_BATCH_SETTLE.RUN_DAILY -> both Shell and Java must resolve!
    cg_callers = runner.invoke(app, ["--root", str(ws), "codegraph", "PKG_BATCH_SETTLE.RUN_DAILY", "--mode", "callers", "--json"])
    assert cg_callers.exit_code == 0, cg_callers.output
    edges = json.loads(cg_callers.output)["data"]["edges"]
    resolved_sources = {e["source_symbol_id"] for e in edges if e["resolution_status"] == "resolved"}
    assert any(s.startswith("repo-shell::") for s in resolved_sources)
    assert any(s.startswith("repo-java::") for s in resolved_sources)

    # Query callees of run_daily.sh -> Java, SQL, and PL/SQL all resolved
    cg_callees = runner.invoke(app, ["--root", str(ws), "codegraph", "run_daily.sh", "--mode", "callees", "--depth", "1", "--json"])
    assert cg_callees.exit_code == 0, cg_callees.output
    callees_edges = json.loads(cg_callees.output)["data"]["edges"]
    resolved_targets = {e["target_name"]: e["resolution_status"] for e in callees_edges}
    assert resolved_targets.get("com.example.BatchRunner") == "resolved"
    assert resolved_targets.get("init.sql") == "resolved"
    assert resolved_targets.get("PKG_BATCH_SETTLE.RUN_DAILY") == "resolved"

    # Query table T_ORDERS -> Java BatchRunner reads_table resolved to repo-db::T_ORDERS()
    cg_tbl = runner.invoke(app, ["--root", str(ws), "codegraph", "T_ORDERS", "--mode", "tables", "--json"])
    assert cg_tbl.exit_code == 0, cg_tbl.output
    tbl_edges = json.loads(cg_tbl.output)["data"]["edges"]
    java_reads = [e for e in tbl_edges if e["source_symbol_id"].startswith("repo-java::")]
    assert len(java_reads) == 1
    assert java_reads[0]["resolution_status"] == "resolved"
    assert java_reads[0]["target_symbol_id"] == "repo-db::T_ORDERS()"

    java_meta = next((ws / "kb" / "docs").glob("code/java/*/doc.meta.json"))
    java_doc_id = json.loads(java_meta.read_text(encoding="utf-8"))["doc_id"]
    typed_path = runner.invoke(app, [
        "--root", str(ws), "graph", f"doc:{java_doc_id}", "--depth", "3",
        "--type", "declares,reads_table", "--json",
    ])
    assert typed_path.exit_code == 0, typed_path.output
    paths = json.loads(typed_path.output)["data"]["paths"]
    assert any(
        path["edges"][-1]["predicate"] == "reads_table"
        and path["edges"][-1]["target_node_id"] == "sym:repo-db::T_ORDERS()"
        for path in paths
    )


def test_task_2_2_incremental_codegraph_invalidation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    code_dir = ws / "kb" / "sources" / "files" / "java"
    code_dir.mkdir(parents=True)

    (code_dir / "Caller.java").write_text(
        "package p;\npublic class Caller { public void run() { Target.ping(); } }\n",
        encoding="utf-8",
    )
    (code_dir / "Target.java").write_text(
        "package p;\npublic class Target { public static void ping() {} }\n",
        encoding="utf-8",
    )
    (code_dir / "Unrelated.java").write_text(
        "package p;\npublic class Unrelated { public void helper() {} }\n",
        encoding="utf-8",
    )

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "core",
                "source_type": "local_dir",
                "path": "kb/sources/files/java",
                "path_mappings": [{"glob": "**/*.java", "category": "code", "scenario": "java"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    db_path = ws / "kb" / "index" / "index.sqlite"
    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT target_symbol_id, resolution_status FROM code_edges WHERE target_name = 'Target.ping'"
    ).fetchone()
    assert row == ("core::p.Target.ping()", "resolved")
    conn.close()

    # Modify Target.java: rename ping() -> pong()
    (code_dir / "Target.java").write_text(
        "package p;\npublic class Target { public static void pong() {} }\n",
        encoding="utf-8",
    )
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    conn = sqlite3.connect(str(db_path))
    # Old Target.ping symbol must be gone; Caller's edge must be invalidated to unresolved
    assert conn.execute("SELECT COUNT(*) FROM code_symbols WHERE symbol_id = 'core::p.Target.ping()'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM code_symbols WHERE symbol_id = 'core::p.Target.pong()'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM code_symbols WHERE symbol_id = 'core::p.Unrelated.helper()'").fetchone()[0] == 1
    edge_after = conn.execute(
        "SELECT target_symbol_id, resolution_status FROM code_edges WHERE target_name = 'Target.ping'"
    ).fetchone()
    assert edge_after == (None, "unresolved")
    conn.close()

    # Update Caller.java to call Target.pong() -> old Target.ping edge removed, new edge resolved
    (code_dir / "Caller.java").write_text(
        "package p;\npublic class Caller { public void run() { Target.pong(); } }\n",
        encoding="utf-8",
    )
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM code_edges WHERE target_name = 'Target.ping'").fetchone()[0] == 0
    edge_pong = conn.execute(
        "SELECT target_symbol_id, resolution_status FROM code_edges WHERE target_name = 'Target.pong'"
    ).fetchone()
    assert edge_pong == ("core::p.Target.pong()", "resolved")
    conn.close()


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


def test_index_read_only_and_migrate_relations(tmp_path: Path) -> None:
    import sqlite3

    ws = tmp_path / "ws-rel-sot"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0

    src_dir = ws / "kb" / "sources" / "files" / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "OrderService.java").write_text(
        "package com.acme;\npublic class OrderService { public void createOrder() {} }\n",
        encoding="utf-8",
    )
    docs_dir = ws / "kb" / "sources" / "files" / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "order_spec.md").write_text(
        "# Order Spec\n\n## 1. Overview\n\nCalls OrderService.createOrder for order creation.\n",
        encoding="utf-8",
    )

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "code-src",
                "source_type": "local_dir",
                "path": "kb/sources/files/src",
                "path_mappings": [{"glob": "**/*.java", "category": "code", "scenario": "java"}],
            },
            {
                "source_id": "doc-src",
                "source_type": "local_dir",
                "path": "kb/sources/files/docs",
                "path_mappings": [{"glob": "**/*.md", "category": "product_doc", "scenario": "tech_design"}],
            },
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    # Snapshot all kb/docs files before index --rebuild
    docs_root = ws / "kb" / "docs"
    before_bytes = {
        p.relative_to(docs_root): p.read_bytes()
        for p in sorted(docs_root.rglob("*"))
        if p.is_file()
    }
    reb = runner.invoke(app, ["--root", str(ws), "index", "--rebuild", "--json"])
    assert reb.exit_code == 0, reb.output
    after_bytes = {
        p.relative_to(docs_root): p.read_bytes()
        for p in sorted(docs_root.rglob("*"))
        if p.is_file()
    }
    assert after_bytes == before_bytes

    # Verify origin="inferred" is projected in graph_edges without touching doc.meta.json
    db_path = ws / "kb" / "index" / "index.sqlite"
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='doc_relations'").fetchone() is None
        inferred = conn.execute(
            "SELECT edge_id, origins_json FROM graph_edges WHERE origins_json LIKE '%\"inferred\"%'"
        ).fetchall()
        assert len(inferred) >= 1

    # Test migrate-relations --drop-legacy-drafts --dry-run, apply, and idempotency
    meta_files = sorted(docs_root.glob("*/*/*/doc.meta.json"))
    spec_meta_path = next(p for p in meta_files if "order_spec" in p.read_text(encoding="utf-8"))
    code_doc_id = next(
        json.loads(p.read_text(encoding="utf-8"))["doc_id"]
        for p in meta_files
        if p != spec_meta_path
    )
    spec_meta = json.loads(spec_meta_path.read_text(encoding="utf-8"))
    spec_meta["relations"] = [
        {"type": "references", "target_doc_id": code_doc_id, "status": "draft", "note": "legacy auto"},
        {"type": "implements", "target_doc_id": code_doc_id, "status": "confirmed", "note": "human"},
    ]
    spec_meta_path.write_text(json.dumps(spec_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    dry = json.loads(
        runner.invoke(app, ["--root", str(ws), "migrate-relations", "--drop-legacy-drafts", "--dry-run", "--json"]).output
    )["data"]
    assert dry["modified_docs"] == 1
    assert dry["dropped_draft_count"] == 1
    assert dry["stripped_status_count"] == 1
    assert len(json.loads(spec_meta_path.read_text(encoding="utf-8"))["relations"]) == 2

    applied = json.loads(
        runner.invoke(app, ["--root", str(ws), "migrate-relations", "--drop-legacy-drafts", "--json"]).output
    )["data"]
    assert applied["modified_docs"] == 1
    migrated_rels = json.loads(spec_meta_path.read_text(encoding="utf-8"))["relations"]
    assert migrated_rels == [{"type": "implements", "target_doc_id": code_doc_id, "note": "human"}]

    # Idempotent rerun
    rerun = json.loads(
        runner.invoke(app, ["--root", str(ws), "migrate-relations", "--drop-legacy-drafts", "--json"]).output
    )["data"]
    assert rerun["modified_docs"] == 0

    # Rebuild and verify inferred edge remains in graph_edges
    assert runner.invoke(app, ["--root", str(ws), "index", "--rebuild"]).exit_code == 0
    with sqlite3.connect(str(db_path)) as conn:
        inferred2 = conn.execute(
            "SELECT edge_id FROM graph_edges WHERE origins_json LIKE '%\"inferred\"%'"
        ).fetchall()
        assert len(inferred2) >= 1

    # Legacy doc_relations table triggers INDEX_REBUILD_REQUIRED
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("CREATE TABLE doc_relations (source_doc_id TEXT, relation_type TEXT, target_doc_id TEXT)")
        conn.commit()
    browse_res = runner.invoke(app, ["--root", str(ws), "browse", "--json"])
    assert browse_res.exit_code != 0
    assert json.loads(browse_res.output)["errors"][0]["code"] == "INDEX_REBUILD_REQUIRED"
    assert runner.invoke(app, ["--root", str(ws), "index", "--rebuild"]).exit_code == 0
