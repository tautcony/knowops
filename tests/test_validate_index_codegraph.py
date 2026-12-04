"""Tests for Tasks 3.1–3.4: validate, index, rebuild, committing recovery, and multi-lang CodeGraph."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import yaml
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.parsers.code.java import parse_java
from kb_cli.parsers.code.pkg_prc import parse_pkg_prc
from kb_cli.parsers.code.shell import parse_shell
from kb_cli.parsers.code.sql import parse_sql

runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def test_codegraph_parsers_multilang() -> None:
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
    jres = parse_java(java_src, doc_id="d1", repo_id="core", commit_sha="abc1234", file_path="src/AuthService.java")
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
    sres = parse_sql(sql_src, doc_id="d2", repo_id="core", commit_sha="abc1234", file_path="db/settle.sql")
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
    pres = parse_pkg_prc(pkg_src, doc_id="d3", repo_id="core", commit_sha="abc1234", file_path="db/pkg_settle.pkg")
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
    shres = parse_shell(sh_src, doc_id="d4", repo_id="core", commit_sha="abc1234", file_path="scripts/run.sh")
    assert any(s.kind == "script" for s in shres.symbols)
    assert any(s.kind == "function" and s.name == "run_job" for s in shres.symbols)
    assert any(e.edge_type == "uses_config" and e.target_name == "BATCH_HOME" for e in shres.edges)
    assert any(e.edge_type == "calls" and e.target_name == "./notify.sh" for e in shres.edges)


def test_validate_read_only_and_exit_code_2(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    docs_dir = ws / "kb" / "sources" / "files" / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "guide.md").write_text("# 测试指南\n\n## 1. 说明\n\n正常文档内容。\n", encoding="utf-8")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "local-docs",
                "source_type": "local_dir",
                "path": "kb/sources/files/docs",
                "path_mappings": [
                    {"glob": "**/*", "category": "product_doc", "scenario": "tech_design", "owner": "doc-owner"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    res = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert res.exit_code == 0, res.output

    # Corrupt doc.meta.json with invalid category/scenario and broken relation
    meta_files = list((ws / "kb" / "docs").glob("*/*/*/doc.meta.json"))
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


def test_index_rebuild_and_repo_codegraph_recompute(tmp_path: Path) -> None:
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
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    conn = sqlite3.connect(str(ws / "kb" / "index" / "index.sqlite"))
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

    conn = sqlite3.connect(str(ws / "kb" / "index" / "index.sqlite"))
    row2 = conn.execute("SELECT resolution_status FROM code_edges WHERE target_name LIKE '%ping%'").fetchone()
    conn.close()
    assert row2 is not None and row2[0] == "unresolved"

    # Rebuild from kb/docs/ alone (delete index.sqlite + catalog.json first)
    (ws / "kb" / "index" / "index.sqlite").unlink()
    (ws / "kb" / "index" / "catalog.json").unlink()
    reb = runner.invoke(app, ["--root", str(ws), "index", "--rebuild", "--json"])
    assert reb.exit_code == 0, reb.output
    reb_data = json.loads(reb.output)["data"]
    assert reb_data["rebuild_state"] == "ready"
    assert reb_data["generation_id"] == 1
    assert (ws / "kb" / "index" / "catalog.json").is_file()


def test_code_auto_mapping_python_and_generic_codegraph(tmp_path: Path) -> None:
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
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    run_res = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"])
    assert run_res.exit_code == 0, run_res.output

    # Verify auto mapping routed .py -> code/python, .ts -> code/js_ts, .vue -> code/vue, .go -> code/general, .md -> product_doc/requirement_spec
    assert len(list((ws / "kb" / "docs" / "code" / "python").glob("*/doc.meta.json"))) == 2
    assert len(list((ws / "kb" / "docs" / "code" / "js_ts").glob("*/doc.meta.json"))) == 1
    assert len(list((ws / "kb" / "docs" / "code" / "vue").glob("*/doc.meta.json"))) == 1
    assert len(list((ws / "kb" / "docs" / "code" / "general").glob("*/doc.meta.json"))) == 1
    assert len(list((ws / "kb" / "docs" / "product_doc" / "requirement_spec").glob("*/doc.meta.json"))) == 1

    # Query Python symbols and callers/config in CodeGraph
    py_sym = runner.invoke(app, ["--root", str(ws), "codegraph", "OrderService.process", "--mode", "symbol", "--json"])
    assert py_sym.exit_code == 0, py_sym.output
    py_data = json.loads(py_sym.output)["data"]
    assert len(py_data["symbols"]) >= 1
    assert py_data["symbols"][0]["lang"] == "python"

    py_callers = runner.invoke(app, ["--root", str(ws), "codegraph", "compute_total", "--mode", "callers", "--json"])
    assert py_callers.exit_code == 0, py_callers.output
    assert len(json.loads(py_callers.output)["data"]["edges"]) >= 1

    py_cfg = runner.invoke(app, ["--root", str(ws), "codegraph", "ORDER_MODE", "--mode", "config", "--json"])
    assert py_cfg.exit_code == 0, py_cfg.output
    assert len(json.loads(py_cfg.output)["data"]["edges"]) >= 1

    # Query dedicated JS/TS TypeScript symbols & config in CodeGraph
    ts_sym = runner.invoke(app, ["--root", str(ws), "codegraph", "fetchOrder", "--mode", "symbol", "--json"])
    assert ts_sym.exit_code == 0, ts_sym.output
    ts_data = json.loads(ts_sym.output)["data"]
    assert len(ts_data["symbols"]) >= 1
    assert ts_data["symbols"][0]["lang"] == "typescript"

    ts_cfg = runner.invoke(app, ["--root", str(ws), "codegraph", "API_ENDPOINT", "--mode", "config", "--json"])
    assert ts_cfg.exit_code == 0, ts_cfg.output
    assert len(json.loads(ts_cfg.output)["data"]["edges"]) >= 1

    # Query generic Go fallback symbols & config in CodeGraph
    go_sym = runner.invoke(app, ["--root", str(ws), "codegraph", "runWorker", "--mode", "symbol", "--json"])
    assert go_sym.exit_code == 0, go_sym.output
    go_data = json.loads(go_sym.output)["data"]
    assert len(go_data["symbols"]) >= 1
    assert go_data["symbols"][0]["lang"] == "go"

    go_cfg = runner.invoke(app, ["--root", str(ws), "codegraph", "WORKER_QUEUE", "--mode", "config", "--json"])
    assert go_cfg.exit_code == 0, go_cfg.output
    assert len(json.loads(go_cfg.output)["data"]["edges"]) >= 1
