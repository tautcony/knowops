"""Tests for Tasks 3.1–3.4: validate, index, rebuild, committing recovery, and multi-lang AST."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import warnings
from pathlib import Path

import yaml
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.parsers.code.java import JavaCodeParser
from kb_cli.parsers.code.pkg_prc import PkgPrcCodeParser
from kb_cli.parsers.code.python import PythonCodeParser
from kb_cli.parsers.code.shell import ShellCodeParser
from kb_cli.parsers.code.sql import SqlCodeParser
from kb_cli.parsers.models import ParserContext

runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def test_ast_parsers_multilang() -> None:
    java_src = """package com.example.auth;
import java.util.Map;
public class AuthService extends BaseService implements Signable {
    @Value("${AUTH_CLOCK_SKEW_SEC:30}")
    private int skew;

    public String sign(String token) {
        return sign(token, 3600L);
    }

    public String sign(String token, long ttl) {
        String env = System.getenv("SIGN_SECRET_ENV");
        return token + ttl;
    }
}
"""
    jres = JavaCodeParser().parse_source_text(
        java_src,
        ParserContext(doc_id="d1", source_id="core", commit_sha="abc1234", rel_path="src/AuthService.java"),
    )[0]
    method_ids = [s.symbol_id for s in jres.symbols if s.kind == "method"]
    assert "core::com.example.auth.AuthService.sign(String)" in method_ids
    assert "core::com.example.auth.AuthService.sign(String,long)" in method_ids
    edge_types = {e.edge_type for e in jres.edges}
    assert {"imports", "extends", "implements", "calls", "uses_config"} <= edge_types
    cfg_targets = {e.target_name for e in jres.edges if e.edge_type == "uses_config"}
    assert "AUTH_CLOCK_SKEW_SEC" in cfg_targets
    assert "SIGN_SECRET_ENV" in cfg_targets

    sql_src = """CREATE TABLE T_SETTLE_LOG (id INT, status VARCHAR(20));
INSERT INTO T_SETTLE_LOG SELECT id, status FROM T_TXN_DETAIL;
"""
    sres = SqlCodeParser().parse_source_text(
        sql_src,
        ParserContext(doc_id="d2", source_id="core", commit_sha="abc1234", rel_path="db/settle.sql"),
    )[0]
    assert any(s.kind == "table" and s.name == "T_SETTLE_LOG" for s in sres.symbols)
    assert any(e.edge_type == "writes_table" and e.target_name == "T_SETTLE_LOG" for e in sres.edges)
    assert any(e.edge_type == "reads_table" and e.target_name == "T_TXN_DETAIL" for e in sres.edges)

    pkg_src = """CREATE OR REPLACE PACKAGE BODY PKG_BATCH_SETTLE AS
  PROCEDURE RUN_DAILY(p_date IN DATE) IS
  BEGIN
    INSERT INTO T_BATCH_RES SELECT * FROM T_ORDERS;
    PKG_NOTIFY.SEND_ALERT();
  END RUN_DAILY;
END PKG_BATCH_SETTLE;
"""
    pres = PkgPrcCodeParser().parse_source_text(
        pkg_src,
        ParserContext(doc_id="d3", source_id="core", commit_sha="abc1234", rel_path="db/pkg_settle.pkg"),
    )[0]
    assert any(s.kind == "package" and s.qualified_name == "PKG_BATCH_SETTLE" for s in pres.symbols)
    assert any(s.kind == "procedure" and s.qualified_name == "PKG_BATCH_SETTLE.RUN_DAILY" for s in pres.symbols)
    assert any(e.edge_type == "writes_table" and e.target_name == "T_BATCH_RES" for e in pres.edges)
    assert any(e.edge_type == "reads_table" and e.target_name == "T_ORDERS" for e in pres.edges)
    assert any(e.edge_type == "calls" and e.target_name == "PKG_NOTIFY.SEND_ALERT" for e in pres.edges)

    sh_src = """#!/bin/bash
run_job() {
  echo "Using $BATCH_HOME"
  sh ./notify.sh
}
run_job
"""
    shres = ShellCodeParser().parse_source_text(
        sh_src,
        ParserContext(doc_id="d4", source_id="core", commit_sha="abc1234", rel_path="scripts/run.sh"),
    )[0]
    assert any(s.kind == "script" for s in shres.symbols)
    assert any(s.kind == "function" and s.name == "run_job" for s in shres.symbols)
    assert any(e.edge_type == "uses_config" and e.target_name == "BATCH_HOME" for e in shres.edges)
    assert any(e.edge_type == "calls" and e.target_name == "./notify.sh" for e in shres.edges)


def test_validate_read_only_and_exit_code_2(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    docs_dir = ws / "sources" / "files" / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "guide.md").write_text("# 测试指南\n\n## 1. 说明\n\n正常文档内容。\n", encoding="utf-8")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "local-docs",
                "source_type": "local_dir",
                "path": "sources/files/docs",
                "path_mappings": [
                    {"glob": "**/*", "category": "product_doc", "scenario": "tech_design", "owner": "doc-owner"}
                ],
            }
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    res = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert res.exit_code == 0, res.output

    # Corrupt doc.meta.json with invalid category/scenario and broken relation
    meta_files = list((ws / "docs").glob("*/*/*/doc.meta.json"))
    assert len(meta_files) == 1
    meta_path = meta_files[0]
    orig_text = meta_path.read_text(encoding="utf-8")
    bad_meta = json.loads(orig_text)
    bad_meta["scenario"] = "java"  # invalid under product_doc
    bad_meta["relations"] = [{"type": "references", "target_doc_id": "non-existent-doc-123"}]
    corrupted_text = json.dumps(bad_meta, ensure_ascii=False, indent=2)
    meta_path.write_text(corrupted_text, encoding="utf-8")

    vres = runner.invoke(app, ["--root", str(ws), "validate", "--strict", "--json"])
    assert vres.exit_code == 2
    payload = json.loads(vres.output)
    assert payload["ok"] is False
    assert payload["errors"][0]["code"] == "VALIDATION_FAILED"
    rules_hit = {v["rule"] for v in payload["errors"][0]["details"]["violations"]}
    assert "taxonomy_invalid_pair" in rules_hit
    assert "broken_relation" in rules_hit
    # Read-only guarantee
    assert meta_path.read_text(encoding="utf-8") == corrupted_text


def test_index_rebuild_and_repo_ast_recompute(tmp_path: Path) -> None:
    remote_repo = tmp_path / "repo"
    remote_repo.mkdir()
    _git(remote_repo, "init", "-b", "main")
    _git(remote_repo, "config", "user.email", "t@example.com")
    _git(remote_repo, "config", "user.name", "T")
    (remote_repo / "src").mkdir()
    (remote_repo / "src" / "Caller.java").write_text(
        "package p;\npublic class Caller { public void run() { Target.ping(); } }\n",
        encoding="utf-8",
    )
    (remote_repo / "src" / "Target.java").write_text(
        "package p;\npublic class Target { public static void ping() {} }\n",
        encoding="utf-8",
    )
    _git(remote_repo, "add", ".")
    _git(remote_repo, "commit", "-m", "v1")

    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "repo1",
                "source_type": "git",
                "url": str(remote_repo),
                "branch": "main",
                "path_mappings": [
                    {"glob": "src/**/*.java", "category": "code", "scenario": "java", "owner": "dev"}
                ],
            }
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    conn = sqlite3.connect(str(ws / "index" / "index.sqlite"))
    row = conn.execute("SELECT resolution_status FROM code_edges WHERE target_name LIKE '%ping%'").fetchone()
    conn.close()
    assert row is not None and row[0] == "resolved"

    # Remove ping() from Target.java and re-run pipeline
    (remote_repo / "src" / "Target.java").write_text(
        "package p;\npublic class Target { public static void pong() {} }\n",
        encoding="utf-8",
    )
    _git(remote_repo, "add", ".")
    _git(remote_repo, "commit", "-m", "v2")

    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    conn = sqlite3.connect(str(ws / "index" / "index.sqlite"))
    row2 = conn.execute("SELECT resolution_status FROM code_edges WHERE target_name LIKE '%ping%'").fetchone()
    conn.close()
    assert row2 is not None and row2[0] == "unresolved"

    # Rebuild from kb/docs/ alone (delete index.sqlite + catalog.json first)
    (ws / "index" / "index.sqlite").unlink()
    (ws / "index" / "catalog.json").unlink()
    reb = runner.invoke(app, ["--root", str(ws), "index", "--rebuild", "--json"])
    assert reb.exit_code == 0, reb.output
    reb_data = json.loads(reb.output)["data"]
    assert reb_data["rebuild_state"] == "ready"
    assert reb_data["generation_id"] == 1
    assert (ws / "index" / "catalog.json").is_file()


def test_code_auto_mapping_python_and_generic_ast(tmp_path: Path) -> None:
    repo = tmp_path / "poly_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "app").mkdir()
    (repo / "app" / "service.py").write_text(
        (
            "import os\n"
            "from app.helper import compute_total\n\n"
            "class OrderService:\n"
            "    def process(self, amount: int) -> int:\n"
            "        mode = os.getenv('ORDER_MODE')\n"
            "        return compute_total(amount)\n"
        ),
        encoding="utf-8",
    )
    (repo / "app" / "helper.py").write_text(
        "def compute_total(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "app" / "client.ts").write_text(
        (
            "import { api } from './api'\n"
            "export class ClientGateway {\n"
            "}\n"
            "export async function fetchOrder(id: string) {\n"
            "  const endpoint = process.env.API_ENDPOINT\n"
            "  return api(id)\n"
            "}\n"
        ),
        encoding="utf-8",
    )
    (repo / "app" / "worker.go").write_text(
        (
            "package main\n"
            "import \"os\"\n"
            "type WorkerPool struct {\n"
            "    Size int\n"
            "}\n"
            "func runWorker() {\n"
            "    _ = os.Getenv(\"WORKER_QUEUE\")\n"
            "}\n"
        ),
        encoding="utf-8",
    )
    (repo / "app" / "Panel.vue").write_text(
        (
            "<template><div /></template>\n"
            "<script setup lang=\"ts\">\n"
            "import { fetchOrder } from './client'\n"
            "function loadPanel() {\n"
            "  return fetchOrder('1')\n"
            "}\n"
            "</script>\n"
        ),
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Polyglot Repo\n\nOverview.\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    ws = tmp_path / "ws"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "poly",
                "source_type": "git",
                "path": str(repo),
                "path_mappings": [
                    {"glob": "**/*", "doc_type": "code/auto"},
                    {"glob": "**/*.md", "doc_type": "product_doc/requirement_spec"},
                ],
            }
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    run_res = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"])
    assert run_res.exit_code == 0, run_res.output

    # Verify auto mapping routed .py -> code/python, .ts -> code/js_ts, .vue -> code/vue, .go -> code/general, .md -> product_doc/requirement_spec
    assert len(list((ws / "docs" / "code" / "python").glob("*/doc.meta.json"))) == 2
    assert len(list((ws / "docs" / "code" / "js_ts").glob("*/doc.meta.json"))) == 1
    assert len(list((ws / "docs" / "code" / "vue").glob("*/doc.meta.json"))) == 1
    assert len(list((ws / "docs" / "code" / "general").glob("*/doc.meta.json"))) == 1
    assert len(list((ws / "docs" / "product_doc" / "requirement_spec").glob("*/doc.meta.json"))) == 1

    # Query Python symbols and callers/config in AST
    py_sym = runner.invoke(app, ["--root", str(ws), "ast", "OrderService.process", "--mode", "symbol", "--json"])
    assert py_sym.exit_code == 0, py_sym.output
    py_data = json.loads(py_sym.output)["data"]
    assert len(py_data["symbols"]) >= 1
    assert py_data["symbols"][0]["lang"] == "python"

    py_callers = runner.invoke(app, ["--root", str(ws), "ast", "compute_total", "--mode", "callers", "--json"])
    assert py_callers.exit_code == 0, py_callers.output
    assert len(json.loads(py_callers.output)["data"]["edges"]) >= 1

    py_cfg = runner.invoke(app, ["--root", str(ws), "ast", "ORDER_MODE", "--mode", "config", "--json"])
    assert py_cfg.exit_code == 0, py_cfg.output
    assert len(json.loads(py_cfg.output)["data"]["edges"]) >= 1

    # Query dedicated JS/TS TypeScript symbols & config in AST
    ts_sym = runner.invoke(app, ["--root", str(ws), "ast", "fetchOrder", "--mode", "symbol", "--json"])
    assert ts_sym.exit_code == 0, ts_sym.output
    ts_data = json.loads(ts_sym.output)["data"]
    assert len(ts_data["symbols"]) >= 1
    assert ts_data["symbols"][0]["lang"] == "typescript"

    ts_cfg = runner.invoke(app, ["--root", str(ws), "ast", "API_ENDPOINT", "--mode", "config", "--json"])
    assert ts_cfg.exit_code == 0, ts_cfg.output
    assert len(json.loads(ts_cfg.output)["data"]["edges"]) >= 1

    # Query generic Go fallback symbols & config in AST
    go_sym = runner.invoke(app, ["--root", str(ws), "ast", "runWorker", "--mode", "symbol", "--json"])
    assert go_sym.exit_code == 0, go_sym.output
    go_data = json.loads(go_sym.output)["data"]
    assert len(go_data["symbols"]) >= 1
    assert go_data["symbols"][0]["lang"] == "go"

    go_cfg = runner.invoke(app, ["--root", str(ws), "ast", "WORKER_QUEUE", "--mode", "config", "--json"])
    assert go_cfg.exit_code == 0, go_cfg.output
    assert len(json.loads(go_cfg.output)["data"]["edges"]) >= 1


def test_source_exclude_and_gitignore_filtering(tmp_path: Path) -> None:
    src_dir = tmp_path / "app_src"
    src_dir.mkdir()
    (src_dir / ".gitignore").write_text("dist/\n*.generated.py\n", encoding="utf-8")
    (src_dir / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (src_dir / "schema.generated.py").write_text("GEN = True\n", encoding="utf-8")
    (src_dir / "dist").mkdir()
    (src_dir / "dist" / "bundle.js").write_text("function bundled(){}\n", encoding="utf-8")
    (src_dir / "static").mkdir()
    (src_dir / "static" / "chunk.js").write_text("function chunk(){}\n", encoding="utf-8")

    ws = tmp_path / "ws"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "app-src",
                "source_type": "local_dir",
                "path": str(src_dir),
                "exclude": ["static/**"],
                "respect_gitignore": True,
                "path_mappings": [{"glob": "**/*", "doc_type": "code/auto"}],
            }
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    res = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"])
    assert res.exit_code == 0, res.output

    # Only main.py should be ingested; .gitignore (dist/bundle.js, schema.generated.py) and exclude (static/chunk.js) are skipped
    py_metas = list((ws / "docs" / "code" / "python").glob("*/doc.meta.json"))
    js_metas = list((ws / "docs" / "code" / "js_ts").glob("*/doc.meta.json"))
    assert len(py_metas) == 1
    assert len(js_metas) == 0


def test_code_doc_git_commit_fetch_branch_mismatch_and_extraction_raw(tmp_path: Path) -> None:
    from kb_cli.core.extraction.profiles import ResolvedProfile
    from kb_cli.core.extraction.queue import _create_job_snapshot
    from kb_cli.core.extraction.validator import load_snapshot_inputs
    from kb_cli.core.pipeline.sync import sync_sources

    repo = tmp_path / "branch_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "service.py").write_text(
        "ERR_MAIN_ONLY = 'E_MAIN_100'\n\ndef run_service():\n    return ERR_MAIN_ONLY\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main v1")
    main_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()

    # Switch local repo to another branch and change service.py
    _git(repo, "checkout", "-b", "feature/wip")
    (repo / "service.py").write_text(
        "ERR_WIP_ONLY = 'E_WIP_200'\n\ndef run_service():\n    return ERR_WIP_200\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "wip v1")

    ws = tmp_path / "ws"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "svc",
                "source_type": "git",
                "path": str(repo),
                "branch": "main",
                "path_mappings": [{"glob": "**/*", "doc_type": "code/auto"}],
            }
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    sync_rep = sync_sources(ws, source_id="svc")
    assert any("feature/wip" in w and "main" in w for w in sync_rep["warnings"])

    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    meta_files = list((ws / "docs" / "code" / "python").glob("*/doc.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    did = meta["doc_id"]
    assert meta["source"]["git"]["branch"] == "main"
    assert meta["source"]["git"]["commit_sha"] == main_sha

    doc_md = (meta_files[0].parent / "doc.md").read_text(encoding="utf-8")
    assert "### 2.1 源码内容" not in doc_md
    assert "### 2.1 关键标识与注释摘要" in doc_md

    # fetch --file raw must return the exact 'main' commit code even though worktree is on 'feature/wip'
    fres = runner.invoke(app, ["--root", str(ws), "fetch", did, "--file", "raw", "--json"])
    assert fres.exit_code == 0, fres.output
    fdata = json.loads(fres.output)["data"]
    assert "ERR_MAIN_ONLY" in fdata["content"]
    assert "ERR_WIP_ONLY" not in fdata["content"]
    assert fdata["origin"].startswith(f"git:{main_sha[:10]}")

    # Extraction snapshot includes inputs/source_raw.py from exact 'main' commit
    prof = ResolvedProfile(
        profile_id="test",
        profile_version="v1",
        agent="acp",
        model="test-model",
        prompt="Extract",
        skills=[],
        timeout_sec=120,
        max_attempts=1,
        max_concurrency=1,
    )
    sdir = _create_job_snapshot(
        ws,
        job_id="enh_test_raw",
        doc_id=did,
        meta=meta,
        base_md=doc_md,
        ref_doc_ids=[],
        profile=prof,
    )
    inputs_map = load_snapshot_inputs(sdir)
    assert "source_raw" in inputs_map
    assert any("ERR_MAIN_ONLY" in ln for ln in inputs_map["source_raw"])


def test_doc_relation_suggestions_and_web_crud(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from kb_cli.web.app import create_app

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "order_engine.py").write_text(
        "def calculate_discount(price: int) -> int:\n    return price - 10\n",
        encoding="utf-8",
    )
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "discount_spec.md").write_text(
        "# Discount Spec\n\nImplemented in order_engine.py via calculate_discount.\n",
        encoding="utf-8",
    )

    ws = tmp_path / "ws"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "code-src",
                "source_type": "local_dir",
                "path": str(src_dir),
                "path_mappings": [{"glob": "**/*", "doc_type": "code/auto"}],
            },
            {
                "source_id": "doc-src",
                "source_type": "local_dir",
                "path": str(docs_dir),
                "path_mappings": [{"glob": "**/*.md", "doc_type": "product_doc/requirement_spec"}],
            },
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    spec_meta = json.loads(next((ws / "docs" / "product_doc").glob("*/*/doc.meta.json")).read_text(encoding="utf-8"))
    code_meta = json.loads(next((ws / "docs" / "code").glob("*/*/doc.meta.json")).read_text(encoding="utf-8"))
    spec_id = spec_meta["doc_id"]
    code_id = code_meta["doc_id"]

    client = TestClient(create_app(ws))
    # doc2code should already be projected as active after pipeline run
    spec_doc = client.get(f"/api/docs/{spec_id}").json()
    assert any(
        r["target_doc_id"] == code_id and r["effective_state"] == "active"
        for r in spec_doc["relations"]["outgoing"]
    )
    code_doc = client.get(f"/api/docs/{code_id}").json()
    assert any(
        r["source_doc_id"] == spec_id and r["effective_state"] == "active"
        for r in code_doc["relations"]["incoming"]
    )
    # code2code must NOT appear in suggestions
    code_sugs = client.get(f"/api/docs/{code_id}/relations/suggestions").json()["suggestions"]
    assert all(s.get("category") != "code" for s in code_sugs)

    draft_edge = next(r for r in spec_doc["relations"]["outgoing"] if r["target_doc_id"] == code_id and r["relation_type"] == "references")
    del_res = client.post("/api/knowledge/edges", json={
        "edge_id": draft_edge["edge_id"],
        "predicate": "references",
        "action": "delete",
        "expected_revision": spec_doc["meta"]["governance"]["revision"],
    })
    assert del_res.status_code == 200, del_res.text
    after_doc = client.get(f"/api/docs/{spec_id}").json()
    assert not any(r["target_doc_id"] == code_id and r["relation_type"] == "references" for r in after_doc["relations"]["outgoing"])


def test_task_2_1_cross_language_ast_resolution(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])

    sh_dir = ws / "sources" / "files" / "shell"
    java_dir = ws / "sources" / "files" / "java"
    db_dir = ws / "sources" / "files" / "db"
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
                "path": "sources/files/shell",
                "path_mappings": [{"glob": "**/*.sh", "category": "code", "scenario": "shell"}],
            },
            {
                "source_id": "repo-java",
                "source_type": "local_dir",
                "path": "sources/files/java",
                "path_mappings": [{"glob": "**/*.java", "category": "code", "scenario": "java"}],
            },
            {
                "source_id": "repo-db",
                "source_type": "local_dir",
                "path": "sources/files/db",
                "path_mappings": [
                    {"glob": "**/*.pkg", "category": "code", "scenario": "db_pkg_prc"},
                    {"glob": "**/*.sql", "category": "code", "scenario": "sql"},
                ],
            },
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    p = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert p.exit_code == 0, p.output

    # Query callers of PKG_BATCH_SETTLE.RUN_DAILY -> both Shell and Java must resolve!
    cg_callers = runner.invoke(app, ["--root", str(ws), "ast", "PKG_BATCH_SETTLE.RUN_DAILY", "--mode", "callers", "--json"])
    assert cg_callers.exit_code == 0, cg_callers.output
    edges = json.loads(cg_callers.output)["data"]["edges"]
    resolved_sources = {e["source_symbol_id"] for e in edges if e["resolution_status"] == "resolved"}
    assert any(s.startswith("repo-shell::") for s in resolved_sources)
    assert any(s.startswith("repo-java::") for s in resolved_sources)

    # Query callees of run_daily.sh -> Java, SQL, and PL/SQL all resolved
    cg_callees = runner.invoke(app, ["--root", str(ws), "ast", "run_daily.sh", "--mode", "callees", "--depth", "1", "--json"])
    assert cg_callees.exit_code == 0, cg_callees.output
    callees_edges = json.loads(cg_callees.output)["data"]["edges"]
    resolved_targets = {e["target_name"]: e["resolution_status"] for e in callees_edges}
    assert resolved_targets.get("com.example.BatchRunner") == "resolved"
    assert resolved_targets.get("init.sql") == "resolved"
    assert resolved_targets.get("PKG_BATCH_SETTLE.RUN_DAILY") == "resolved"

    # Query table T_ORDERS -> Java BatchRunner reads_table resolved to repo-db::T_ORDERS()
    cg_tbl = runner.invoke(app, ["--root", str(ws), "ast", "T_ORDERS", "--mode", "tables", "--json"])
    assert cg_tbl.exit_code == 0, cg_tbl.output
    tbl_edges = json.loads(cg_tbl.output)["data"]["edges"]
    java_reads = [e for e in tbl_edges if e["source_symbol_id"].startswith("repo-java::")]
    assert len(java_reads) == 1
    assert java_reads[0]["resolution_status"] == "resolved"
    assert java_reads[0]["target_symbol_id"] == "repo-db::T_ORDERS()"

    java_meta = next((ws / "docs").glob("code/java/*/doc.meta.json"))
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



def test_task_2_2_incremental_ast_invalidation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    code_dir = ws / "sources" / "files" / "java"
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
                "path": "sources/files/java",
                "path_mappings": [{"glob": "**/*.java", "category": "code", "scenario": "java"}],
            }
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    db_path = ws / "index" / "index.sqlite"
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



def test_index_read_only_and_migrate_relations(tmp_path: Path) -> None:
    import sqlite3

    ws = tmp_path / "ws-rel-sot"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0

    src_dir = ws / "sources" / "files" / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "OrderService.java").write_text(
        "package com.acme;\npublic class OrderService { public void createOrder() {} }\n",
        encoding="utf-8",
    )
    docs_dir = ws / "sources" / "files" / "docs"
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
                "path": "sources/files/src",
                "path_mappings": [{"glob": "**/*.java", "category": "code", "scenario": "java"}],
            },
            {
                "source_id": "doc-src",
                "source_type": "local_dir",
                "path": "sources/files/docs",
                "path_mappings": [{"glob": "**/*.md", "category": "product_doc", "scenario": "tech_design"}],
            },
        ],
    }
    (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    # Snapshot all kb/docs files before index --rebuild
    docs_root = ws / "docs"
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
    db_path = ws / "index" / "index.sqlite"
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


def test_python_ast_parser_suppresses_syntax_warning() -> None:
    src = 'def f():\n    """LaTeX \\{x\\} in docstring."""\n    return "\\{"\n'
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        units = PythonCodeParser().parse_source_text(
            src,
            ParserContext(doc_id="d_py", source_id="core", commit_sha="abc1234", rel_path="pkg/mod.py"),
        )
    assert not any(issubclass(w.category, SyntaxWarning) for w in caught)
    assert any(s.kind == "function" and s.name == "f" for s in units[0].symbols)


def test_java_long_entity_and_symbol_edge_redaction_pass_validation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0
    src = tmp_path / "java-src"
    pkg_dir = src / "org" / "example" / "very" / "deep" / "autoconfigure" / "observation" / "vectorstore"
    pkg_dir.mkdir(parents=True)
    java_file = pkg_dir / "VeryLongVectorStoreObservationAutoConfiguration.java"
    java_file.write_text(
        "package org.example.very.deep.autoconfigure.observation.vectorstore;\n"
        "public class VeryLongVectorStoreObservationAutoConfiguration {\n"
        "    public static class NestedObservationConventionConfigurationProperties {\n"
        "        public String connect() {\n"
        '            String url = "jdbc:postgresql://localhost:5432/db?password=supersecret";\n'
        '            String auth = "Bearer custom-token-value";\n'
        "            return url + auth;\n"
        "        }\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    add_source = runner.invoke(
        app,
        [
            "--root",
            str(ws),
            "source",
            "add",
            "--id",
            "java",
            "--type",
            "local_dir",
            "--path",
            str(src),
            "--category",
            "code",
            "--scenario",
            "java",
        ],
    )
    assert add_source.exit_code == 0, add_source.output

    res = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--source", "java"])
    assert res.exit_code == 0, res.output
    meta_file = next((ws / "docs" / "code" / "java").glob("*/doc.meta.json"))
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert any(len(e) > 128 for e in meta["entities"])
    doc_md = (meta_file.parent / "doc.md").read_text(encoding="utf-8")
    assert "supersecret" not in doc_md
    assert "custom-token-value" not in doc_md


def test_tree_sitter_js_ts_tsx_vue_ast_extraction() -> None:
    from kb_cli.parsers.code.js_ts import JsTsCodeParser
    from kb_cli.parsers.models import ParserContext

    parser = JsTsCodeParser()

    ts_src = """\
import { BaseClient } from "./base";
export interface IRunner extends Runnable, Serializable<string> {
  run(): void;
}
export class ServiceClient extends BaseClient implements IRunner {
  async run(id: string): Promise<void> {
    const endpoint = process.env.SERVICE_URL;
    this.helper(id, endpoint);
  }
  private helper(id: string, url?: string): void {
    dispatchRequest(id, url);
  }
}
export const fetchSummary = async (
  key: string,
): Promise<string> => {
  return loadCache(key);
};
"""
    ts_unit = parser.parse_text(
        ts_src,
        ParserContext(doc_id="d1", source_id="repo1", commit_sha="abc", rel_path="src/client.ts"),
    )[0]
    sym_by_name = {s.name: s for s in ts_unit.symbols}
    assert sym_by_name["ServiceClient"].kind == "class"
    assert sym_by_name["ServiceClient"].end_line > sym_by_name["ServiceClient"].start_line
    assert sym_by_name["IRunner"].kind == "interface"
    assert sym_by_name["run"].kind == "method"
    assert sym_by_name["fetchSummary"].kind == "function"
    assert sym_by_name["fetchSummary"].end_line > sym_by_name["fetchSummary"].start_line
    edge_pairs = {(e.edge_type, e.target_name) for e in ts_unit.edges}
    assert ("imports", "./base") in edge_pairs
    assert ("extends", "BaseClient") in edge_pairs
    assert ("implements", "IRunner") in edge_pairs
    assert ("extends", "Runnable") in edge_pairs
    assert ("extends", "Serializable") in edge_pairs
    assert ("uses_config", "SERVICE_URL") in edge_pairs
    assert ("calls", "helper") in edge_pairs
    assert ("calls", "dispatchRequest") in edge_pairs
    assert ("calls", "loadCache") in edge_pairs

    tsx_src = """\
export const Card = ({ title }: { title: string }) => {
  const tag = import.meta.env.VITE_TAG;
  return <div title={tag}>{formatTitle(title)}</div>;
};
"""
    tsx_unit = parser.parse_text(
        tsx_src,
        ParserContext(doc_id="d2", source_id="repo1", commit_sha="abc", rel_path="src/Card.tsx"),
    )[0]
    assert any(s.name == "Card" and s.kind == "function" for s in tsx_unit.symbols)
    assert any(e.edge_type == "calls" and e.target_name == "formatTitle" for e in tsx_unit.edges)
    assert any(e.edge_type == "uses_config" and e.target_name == "VITE_TAG" for e in tsx_unit.edges)

    vue_src = """\
<template><div>{{ count }}</div></template>
<script setup lang="ts">
import { ref } from "vue";
const count = ref<number>(0);
const increment = (): void => {
  count.value += 1;
  notifyChange(count.value);
};
</script>
"""
    vue_unit = parser.parse_text(
        vue_src,
        ParserContext(doc_id="d3", source_id="repo1", commit_sha="abc", rel_path="src/Counter.vue"),
    )[0]
    inc_sym = next(s for s in vue_unit.symbols if s.name == "increment")
    assert inc_sym.start_line == 5
    assert inc_sym.end_line == 8
    assert any(e.edge_type == "imports" and e.target_name == "vue" for e in vue_unit.edges)
    assert any(e.edge_type == "calls" and e.source_symbol_id == inc_sym.symbol_id and e.target_name == "notifyChange" for e in vue_unit.edges)



