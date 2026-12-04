"""Real troubleshooting evaluation suite exercising kb-cli progressive retrieval."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml
from typer.testing import CliRunner

from kb_cli.cli import app

runner = CliRunner()


def _invoke_json(root: Path, args: list[str], *, expect_exit: int = 0) -> dict:
    res = runner.invoke(app, ["--root", str(root), "--json", *args])
    assert res.exit_code == expect_exit, f"cmd={args} exit={res.exit_code} out={res.stdout}"
    return json.loads(res.stdout)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "eval@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Eval"], cwd=repo_dir, check=True, capture_output=True)


def _git_commit_all(repo_dir: Path, message: str) -> None:
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_dir, check=True, capture_output=True)


def _setup_troubleshooting_workspace(tmp_path: Path) -> tuple[Path, Path]:
    ws = tmp_path / "kb_ws"
    git_origin = tmp_path / "core_backend_origin"
    ops_dir = tmp_path / "ops_docs"

    _init_git_repo(git_origin)
    (git_origin / "java").mkdir(parents=True)
    (git_origin / "pkg").mkdir(parents=True)
    (git_origin / "shell").mkdir(parents=True)

    (git_origin / "java" / "BatchSettleService.java").write_text(
        """package com.example.settle;

public class BatchSettleService {
    @Value("${batch.settle.fetch_size}")
    private int fetchSize;

    public void executeDaily() {
        runDaily();
    }

    public void runDaily() {
        // Calls PL/SQL PKG_BATCH_SETTLE.RUN_DAILY for ORA-01555 batch window
        invokePkg("PKG_BATCH_SETTLE.RUN_DAILY");
    }

    private void invokePkg(String proc) {}
}
""",
        encoding="utf-8",
    )

    (git_origin / "pkg" / "pkg_batch_settle.sql").write_text(
        """CREATE OR REPLACE PACKAGE BODY PKG_BATCH_SETTLE AS
  PROCEDURE RUN_DAILY IS
  BEGIN
    INSERT INTO T_SETTLE_RESULT SELECT * FROM T_SETTLE_DETAIL;
  END RUN_DAILY;
END PKG_BATCH_SETTLE;
/
""",
        encoding="utf-8",
    )

    (git_origin / "shell" / "run_settle.sh").write_text(
        """#!/usr/bin/env bash
export FETCH_SIZE="${batch.settle.fetch_size:-5000}"
echo "Running PKG_BATCH_SETTLE.RUN_DAILY"
""",
        encoding="utf-8",
    )
    _git_commit_all(git_origin, "initial backend code")

    # Local docs directory with product_doc, config_files, defect log, and an unsupported .docx
    (ops_dir / "batch_api").mkdir(parents=True)
    (ops_dir / "config").mkdir(parents=True)
    (ops_dir / "issues").mkdir(parents=True)

    (ops_dir / "batch_api" / "settle_batch_api.md").write_text(
        """# 日终清算批量接口说明

## 接口概览

日终清算通过 `BatchSettleService.runDaily` 调度 `PKG_BATCH_SETTLE.RUN_DAILY` 处理 `T_SETTLE_DETAIL`。

## 异常处理

若出现 `ORA-01555` 快照过旧错误，需检查 `batch.settle.fetch_size` 与长事务提交频率。
""",
        encoding="utf-8",
    )

    (ops_dir / "config" / "settle.properties").write_text(
        """batch.settle.fetch_size=5000
db.password=SuperSecret123!
""",
        encoding="utf-8",
    )

    (ops_dir / "issues" / "ora_01555_incident.md").write_text(
        """# 生产故障：日终批量 ORA-01555

## 故障现象

批处理读取 `T_SETTLE_DETAIL` 时触发 `ORA-01555: snapshot too old`。

## 处置建议

历史故障单建议将 `batch.settle.fetch_size` 调整为 `1000` 以缩短游标持有时间。
""",
        encoding="utf-8",
    )

    # Unsupported file format to trigger degraded_sources
    (ops_dir / "issues" / "legacy_runbook.bin").write_bytes(b"\x00\x01\x02fake-binary")

    _invoke_json(ws, ["init"])

    # Configure registry with explicit path_mappings for code & ops docs
    registry = {
        "version": 1,
        "sources": [
            {
                "source_id": "core-backend-git",
                "source_type": "git",
                "url": str(git_origin),
                "branch": "main",
                "path_mappings": [
                    {"glob": "java/**/*.java", "category": "code", "scenario": "java", "owner": "team-settle"},
                    {"glob": "pkg/**/*.sql", "category": "code", "scenario": "db_pkg_prc", "owner": "team-dba"},
                    {"glob": "shell/**/*.sh", "category": "code", "scenario": "shell", "owner": "team-ops"},
                ],
            },
            {
                "source_id": "ops-docs",
                "source_type": "local_dir",
                "path": str(ops_dir),
                "path_mappings": [
                    {"glob": "batch_api/**/*.md", "category": "product_doc", "scenario": "batch_api", "owner": "team-pm"},
                    {"glob": "config/**/*", "category": "other", "scenario": "config_files", "owner": "team-ops"},
                    {
                        "glob": "issues/**/*",
                        "category": "test",
                        "scenario": "defect_drill_prod_issues",
                        "owner": "team-qa",
                    },
                ],
            },
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(registry, sort_keys=False), encoding="utf-8")

    _invoke_json(ws, ["pipeline", "run", "--all"])
    return ws, ops_dir


def test_troubleshooting_eval_suite(tmp_path: Path) -> None:
    ws, ops_dir = _setup_troubleshooting_workspace(tmp_path)

    # 1. Cross-category troubleshooting search ("ORA-01555" across code, product_doc, test)
    ora_search = _invoke_json(ws, ["search", "ORA-01555"])
    assert ora_search["ok"] is True
    categories_hit = {h["category"] for h in ora_search["data"]["hits"]}
    assert {"code", "product_doc", "test"}.issubset(categories_hit)

    # 2. Code call chains & table/config edges via kb-cli codegraph
    sym_res = _invoke_json(ws, ["codegraph", "BatchSettleService", "--mode", "symbol"])
    assert any(s["qualified_name"] == "com.example.settle.BatchSettleService.runDaily" for s in sym_res["data"]["symbols"])

    callees_res = _invoke_json(ws, ["codegraph", "executeDaily", "--mode", "callees", "--lang", "java"])
    assert any(e["edge_type"] == "calls" and "runDaily" in e["target_name"] for e in callees_res["data"]["edges"])

    pkg_res = _invoke_json(ws, ["codegraph", "PKG_BATCH_SETTLE.RUN_DAILY", "--mode", "symbol", "--lang", "plsql"])
    assert any(s["kind"] == "procedure" and s["qualified_name"] == "PKG_BATCH_SETTLE.RUN_DAILY" for s in pkg_res["data"]["symbols"])

    tbl_res = _invoke_json(ws, ["codegraph", "T_SETTLE_DETAIL", "--mode", "tables"])
    assert any(e["edge_type"] == "reads_table" and e["target_name"] == "T_SETTLE_DETAIL" for e in tbl_res["data"]["edges"])

    cfg_res = _invoke_json(ws, ["codegraph", "batch.settle.fetch_size", "--mode", "config"])
    assert len(cfg_res["data"]["edges"]) >= 1

    # 3. Conflict juxtaposition + pre-persistence redaction + curated.notes + needs_review
    api_hit = next(h for h in ora_search["data"]["hits"] if h["scenario"] == "batch_api")
    api_doc_id = api_hit["doc_id"]

    # Mark batch_api doc as published with a curated.notes annotation
    _invoke_json(
        ws,
        [
            "review",
            api_doc_id,
            "--status",
            "published",
            "--note",
            "人工批注：生产核定 batch.settle.fetch_size=2000",
        ],
    )

    # Update the published doc so update_state becomes needs_review and revision increments
    api_file = ops_dir / "batch_api" / "settle_batch_api.md"
    api_file.write_text(api_file.read_text(encoding="utf-8") + "\n补充：已关联最新演练记录。\n", encoding="utf-8")
    _invoke_json(ws, ["pipeline", "run", "--all"])

    # Stale revision fetch must fail with REVISION_MISMATCH
    mismatch = _invoke_json(
        ws,
        ["fetch", api_doc_id, "--lines", "1-10", "--revision", str(api_hit["revision"])],
        expect_exit=1,
    )
    assert mismatch["ok"] is False
    assert mismatch["errors"][0]["code"] == "REVISION_MISMATCH"
    current_rev = mismatch["data"]["current_revision"]
    assert current_rev > api_hit["revision"]

    # Re-fetch with current revision + --with-meta
    fetched = _invoke_json(
        ws,
        ["fetch", api_doc_id, "--lines", "1-20", "--revision", str(current_rev), "--with-meta"],
    )
    assert fetched["data"]["update_state"] == "needs_review"
    assert "人工批注：生产核定 batch.settle.fetch_size=2000" in fetched["data"]["meta"]["curated"]["notes"]

    # --exclude-needs-review hides the needs_review doc
    nr_excluded = _invoke_json(ws, ["search", "ORA-01555", "--exclude-needs-review"])
    assert all(h["doc_id"] != api_doc_id for h in nr_excluded["data"]["hits"])

    # Conflict juxtaposition: config_files (5000, with redacted password) vs defect_drill_prod_issues (1000)
    cfg_search = _invoke_json(ws, ["search", "batch.settle.fetch_size"])
    cfg_hits = {h["scenario"]: h for h in cfg_search["data"]["hits"]}
    assert "config_files" in cfg_hits and "defect_drill_prod_issues" in cfg_hits

    cfg_doc = _invoke_json(
        ws,
        ["fetch", cfg_hits["config_files"]["doc_id"], "--revision", str(cfg_hits["config_files"]["revision"])],
    )
    assert "5000" in cfg_doc["data"]["content"]
    assert "SuperSecret123!" not in cfg_doc["data"]["content"]

    issue_doc = _invoke_json(
        ws,
        [
            "fetch",
            cfg_hits["defect_drill_prod_issues"]["doc_id"],
            "--revision",
            str(cfg_hits["defect_drill_prod_issues"]["revision"]),
        ],
    )
    assert "1000" in issue_doc["data"]["content"]

    # 4. Zero-hit query still discloses degraded_sources (unsupported .docx in ops-docs)
    zero_hit = _invoke_json(ws, ["search", "NON_EXISTENT_ERROR_XYZ"])
    assert zero_hit["data"]["hits"] == []
    assert any(
        d["source_id"] == "ops-docs" and d["unsupported_count"] >= 1
        for d in zero_hit["degraded_sources"]
    )
