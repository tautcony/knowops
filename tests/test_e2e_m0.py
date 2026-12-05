"""M0 End-to-End Integration Tests (Tasks 4.1, 4.2, 4.3)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml
from typer.testing import CliRunner

from kb_cli.cli import app

runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _create_sample_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "dev@example.com")
    _git(repo_dir, "config", "user.name", "Dev")

    (repo_dir / "src" / "main" / "java" / "com" / "kb").mkdir(parents=True)
    (repo_dir / "src" / "main" / "java" / "com" / "kb" / "AuthService.java").write_text(
        """package com.kb;

public class AuthService {
    @Value("${AUTH_CLOCK_SKEW_SEC:30}")
    private int clockSkew;

    // 鉴权签名校验，异常抛出 KP_AUTH_001
    public boolean verifyToken(String token) {
        return verifyToken(token, 300L);
    }

    public boolean verifyToken(String token, long ttlSec) {
        String secret = System.getenv("AUTH_SIGN_KEY");
        if (token == null) {
            throw new RuntimeException("KP_AUTH_001");
        }
        return secret != null && ttlSec > 0;
    }
}
""",
        encoding="utf-8",
    )

    (repo_dir / "src" / "main" / "resources").mkdir(parents=True)
    (repo_dir / "src" / "main" / "resources" / "application.properties").write_text(
        "AUTH_CLOCK_SKEW_SEC=30\nDB_PASSWORD=super_secret_pw_999\n",
        encoding="utf-8",
    )

    (repo_dir / "db" / "sql").mkdir(parents=True)
    (repo_dir / "db" / "sql" / "schema.sql").write_text(
        "CREATE TABLE T_AUTH_AUDIT (id INT, user_id VARCHAR(64));\n"
        "INSERT INTO T_AUTH_AUDIT SELECT id, user_id FROM T_USER_SESSION;\n",
        encoding="utf-8",
    )

    (repo_dir / "db" / "procedures").mkdir(parents=True)
    (repo_dir / "db" / "procedures" / "pkg_settle.pkg").write_text(
        """CREATE OR REPLACE PACKAGE BODY PKG_BATCH_SETTLE AS
  PROCEDURE RUN_DAILY(p_date IN DATE) IS
  BEGIN
    INSERT INTO T_SETTLE_RESULT SELECT * FROM T_AUTH_AUDIT;
  END RUN_DAILY;
END PKG_BATCH_SETTLE;
""",
        encoding="utf-8",
    )

    (repo_dir / "scripts" / "shell").mkdir(parents=True)
    (repo_dir / "scripts" / "shell" / "run_batch.sh").write_text(
        """#!/bin/bash
run_settle() {
  echo "Home: $BATCH_HOME"
  sh ./cleanup.sh
}
run_settle
""",
        encoding="utf-8",
    )

    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "Initial sample repo")


def test_codegraph_not_ready_before_git_sync(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])
    docs_dir = ws / "kb" / "sources" / "files" / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "intro.md").write_text("# 介绍\n\n## 1. 概述\n\n纯文档工作区。\n", encoding="utf-8")
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "local-docs",
                "source_type": "local_dir",
                "path": "kb/sources/files/docs",
                "path_mappings": [{"glob": "**/*", "category": "product_doc", "scenario": "tech_design"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    # browse works, codegraph returns CODEGRAPH_NOT_READY
    bres = runner.invoke(app, ["--root", str(ws), "browse", "--json"])
    assert bres.exit_code == 0
    assert json.loads(bres.output)["data"]["total"] == 1

    cgres = runner.invoke(app, ["--root", str(ws), "codegraph", "Foo", "--json"])
    assert cgres.exit_code == 1
    assert json.loads(cgres.output)["errors"][0]["code"] == "CODEGRAPH_NOT_READY"


def test_m0_end_to_end_vertical_slice(tmp_path: Path) -> None:
    repo_dir = tmp_path / "sample_repo"
    _create_sample_git_repo(repo_dir)

    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])

    local_docs = ws / "kb" / "sources" / "files" / "product_doc"
    local_docs.mkdir(parents=True, exist_ok=True)
    (local_docs / "auth_design.md").write_text(
        "# 统一鉴权技术方案\n\n## 1. 鉴权流程\n\n核心鉴权服务负责校验 Token，异常返回 KP_AUTH_001。\n",
        encoding="utf-8",
    )
    (local_docs / "legacy.bin").write_bytes(b"\x00\x01\x02binary-blob")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "core-backend-git",
                "source_type": "git",
                "url": str(repo_dir),
                "branch": "main",
                "path_mappings": [
                    {"glob": "src/main/java/**/*.java", "category": "code", "scenario": "java", "owner": "code-owner"},
                    {"glob": "db/sql/**/*.sql", "category": "code", "scenario": "sql", "owner": "code-owner"},
                    {"glob": "db/procedures/**/*.{sql,pkg,prc}", "category": "code", "scenario": "db_pkg_prc", "owner": "code-owner"},
                    {"glob": "scripts/shell/**/*.sh", "category": "code", "scenario": "shell", "owner": "code-owner"},
                    {"glob": "src/main/resources/**/*.{yml,yaml,properties,xml}", "category": "other", "scenario": "config_files", "owner": "ops-owner"},
                ],
            },
            {
                "source_id": "local-product-docs",
                "source_type": "local_dir",
                "path": "kb/sources/files/product_doc",
                "path_mappings": [
                    {"glob": "**/*", "category": "product_doc", "scenario": "tech_design", "owner": "arch-owner"}
                ],
            },
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    # 1. Run full pipeline
    p1 = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert p1.exit_code == 0, p1.output
    p1_data = json.loads(p1.output)["data"]
    assert p1_data["index"]["indexed_docs"] == 6  # 5 git files + 1 md file
    assert p1_data["index"]["code_symbols"] > 0

    # Verify redaction on application.properties
    cfg_docs = list((ws / "kb" / "docs" / "other" / "config_files").glob("*/doc.md"))
    assert len(cfg_docs) == 1
    cfg_text = cfg_docs[0].read_text(encoding="utf-8")
    assert "super_secret_pw_999" not in cfg_text
    assert "<REDACTED:SECRET>" in cfg_text

    # 2. Criterion 1: Idempotent rerun
    p2 = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert p2.exit_code == 0, p2.output
    assert json.loads(p2.output)["data"]["sync"]["total_queued"] == 0

    # 3. Criterion 4: Chinese 2-char search, error code search, regex search, browse, codegraph
    s_zh = runner.invoke(app, ["--root", str(ws), "search", "鉴权", "--json"])
    assert s_zh.exit_code == 0, s_zh.output
    s_zh_payload = json.loads(s_zh.output)
    assert len(s_zh_payload["data"]["hits"]) >= 2
    assert len(s_zh_payload["degraded_sources"]) == 1  # legacy.docx unsupported in local-product-docs

    s_err = runner.invoke(app, ["--root", str(ws), "search", "KP_AUTH_001", "--category", "code", "--json"])
    assert s_err.exit_code == 0, s_err.output
    err_hits = json.loads(s_err.output)["data"]["hits"]
    assert len(err_hits) == 1
    java_doc_id = err_hits[0]["doc_id"]

    s_zero = runner.invoke(app, ["--root", str(ws), "search", "NON_EXISTENT_TERM_XYZ", "--json"])
    assert s_zero.exit_code == 0
    zero_payload = json.loads(s_zero.output)
    assert zero_payload["data"]["hits"] == []
    assert zero_payload["degraded_sources"][0]["unsupported_count"] == 1

    # CodeGraph queries across languages
    cg_sym = runner.invoke(app, ["--root", str(ws), "codegraph", "verifyToken", "--mode", "symbol", "--lang", "java", "--json"])
    assert cg_sym.exit_code == 0, cg_sym.output
    assert len(json.loads(cg_sym.output)["data"]["symbols"]) == 2  # overloaded methods
    graph_declares = runner.invoke(app, ["--root", str(ws), "graph", f"doc:{java_doc_id}", "--depth", "1", "--type", "declares", "--json"])
    assert graph_declares.exit_code == 0, graph_declares.output
    graph_paths = json.loads(graph_declares.output)["data"]["paths"]
    assert graph_paths and graph_paths[0]["edges"][0]["predicate"] == "declares"

    cg_tbl = runner.invoke(app, ["--root", str(ws), "codegraph", "T_AUTH_AUDIT", "--mode", "tables", "--json"])
    assert cg_tbl.exit_code == 0, cg_tbl.output
    assert len(json.loads(cg_tbl.output)["data"]["edges"]) >= 2

    cg_cfg = runner.invoke(app, ["--root", str(ws), "codegraph", "BATCH_HOME", "--mode", "config", "--lang", "shell", "--json"])
    assert cg_cfg.exit_code == 0, cg_cfg.output
    assert len(json.loads(cg_cfg.output)["data"]["edges"]) == 1

    # 4. Fetch with --revision and REVISION_MISMATCH
    f1 = runner.invoke(app, ["--root", str(ws), "fetch", java_doc_id, "--lines", "1-10", "--revision", "1", "--with-meta", "--json"])
    assert f1.exit_code == 0, f1.output
    assert json.loads(f1.output)["data"]["revision"] == 1

    f_bad = runner.invoke(app, ["--root", str(ws), "fetch", java_doc_id, "--lines", "1-10", "--revision", "99", "--json"])
    assert f_bad.exit_code == 1
    assert json.loads(f_bad.output)["errors"][0]["code"] == "REVISION_MISMATCH"

    # 5. Review, needs_review filtering, and human-lock exit code 3
    md_doc_id = [h["doc_id"] for h in s_zh_payload["data"]["hits"] if h["doc_id"] != java_doc_id][0]
    assert runner.invoke(app, ["--root", str(ws), "review", md_doc_id, "--status", "published"]).exit_code == 0

    # Update local markdown -> unlocked published -> becomes needs_review
    (local_docs / "auth_design.md").write_text(
        "# 统一鉴权技术方案\n\n## 1. 鉴权流程\n\n更新后的鉴权流程说明，异常返回 KP_AUTH_001。\n",
        encoding="utf-8",
    )
    assert runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    b_excl = runner.invoke(app, ["--root", str(ws), "browse", "--exclude-needs-review", "--json"])
    assert b_excl.exit_code == 0
    excl_ids = {d["doc_id"] for d in json.loads(b_excl.output)["data"]["docs"]}
    assert md_doc_id not in excl_ids

    # Lock md_doc_id and update file again -> pipeline run exits with code 3
    assert runner.invoke(app, ["--root", str(ws), "review", md_doc_id, "--status", "published", "--lock"]).exit_code == 0
    (local_docs / "auth_design.md").write_text(
        "# 统一鉴权技术方案\n\n## 1. 鉴权流程\n\n再次更新，触发人工锁冲突，异常返回 KP_AUTH_001。\n",
        encoding="utf-8",
    )
    p3 = runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"])
    assert p3.exit_code == 3, p3.output
    assert json.loads(p3.output)["errors"][0]["code"] == "HUMAN_LOCK_CONFLICT"

    # Resolve with --accept-proposed
    assert runner.invoke(app, ["--root", str(ws), "merge", md_doc_id, "--accept-proposed"]).exit_code == 0
    assert runner.invoke(app, ["--root", str(ws), "index"]).exit_code == 0

    # Link java_doc_id -> md_doc_id and test expand
    java_meta_path = ws / "kb" / "docs" / "code" / "java" / java_doc_id / "doc.meta.json"
    jmeta = json.loads(java_meta_path.read_text(encoding="utf-8"))
    jmeta["relations"] = [{"type": "implements", "target_doc_id": md_doc_id, "note": "Auth design"}]
    java_meta_path.write_text(json.dumps(jmeta, ensure_ascii=False, indent=2), encoding="utf-8")
    assert runner.invoke(app, ["--root", str(ws), "index"]).exit_code == 0

    exp_res = runner.invoke(app, ["--root", str(ws), "expand", java_doc_id, "--include-entity-candidates", "--json"])
    assert exp_res.exit_code == 0, exp_res.output
    exp_data = json.loads(exp_res.output)["data"]
    assert exp_data["explicit_relations"][0]["target_doc_id"] == md_doc_id
    assert any(c["target_doc_id"] == md_doc_id for c in exp_data["shared_entity_candidates"])
