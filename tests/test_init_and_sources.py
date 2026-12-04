"""Tests for Tasks 1.1, 1.2, and 1.3: CLI skeleton, init, and source registry."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from kb_cli.cli import app

runner = CliRunner()


def test_cli_help() -> None:
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    assert "kb-cli" in res.output
    assert "init" in res.output
    assert "source" in res.output


def test_init_fresh_and_idempotent(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    res = runner.invoke(app, ["init", "--dir", str(ws), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["command"] == "init"
    assert payload["errors"] == []

    # Check required files and directories
    assert (ws / "kb" / "sources" / "registry.yaml").is_file()
    assert (ws / "kb" / "docs").is_dir()
    assert (ws / "kb" / "index").is_dir()
    assert (ws / "rules" / "meta.schema.json").is_file()
    assert (ws / "rules" / "taxonomy.yaml").is_file()
    assert (ws / "rules" / "templates" / "doc_code.md").is_file()
    assert (ws / "reports").is_dir()
    assert (ws / "kb-cli.yaml").is_file()
    assert (ws / ".gitignore").is_file()

    gi_text = (ws / ".gitignore").read_text(encoding="utf-8")
    for expected in [
        "kb/sources/git/",
        "kb/sources/files/",
        "kb/sources/archive/",
        "kb/sources/sync-state.json",
        "kb/index/",
        "kb/docs/**/*.proposed",
        "kb/docs/**/*.proposed.json",
        "reports/",
        ".kb-cli.lock",
        ".env*",
    ]:
        assert expected in gi_text

    # Customize kb-cli.yaml and registry.yaml, then re-run init
    (ws / "kb-cli.yaml").write_text("version: '1.1'\ncustom_marker: true\n", encoding="utf-8")
    (ws / "kb" / "sources" / "registry.yaml").write_text("version: '1.1'\nsources: []\n# keep\n", encoding="utf-8")

    res2 = runner.invoke(app, ["init", "--dir", str(ws), "--json"])
    assert res2.exit_code == 0
    assert "custom_marker: true" in (ws / "kb-cli.yaml").read_text(encoding="utf-8")
    assert "# keep" in (ws / "kb" / "sources" / "registry.yaml").read_text(encoding="utf-8")


def test_uninitialized_workspace_error(tmp_path: Path) -> None:
    empty_dir = tmp_path / "not_a_ws"
    empty_dir.mkdir()
    res = runner.invoke(app, ["--root", str(empty_dir), "--json", "source", "list"])
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert payload["errors"][0]["code"] == "WORKSPACE_NOT_INITIALIZED"


def test_source_add_list_status_and_secret_rejection(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    runner.invoke(app, ["init", "--dir", str(ws)])

    res1 = runner.invoke(
        app,
        [
            "--root",
            str(ws),
            "--json",
            "source",
            "add",
            "--id",
            "core-git",
            "--type",
            "git",
            "--url",
            "https://example.com/repo.git",
            "--branch",
            "main",
            "--auth-env",
            "KB_GIT_TOKEN",
        ],
    )
    assert res1.exit_code == 0, res1.output

    res2 = runner.invoke(
        app,
        [
            "--root",
            str(ws),
            "source",
            "add",
            "--id",
            "local-docs",
            "--type",
            "local_dir",
            "--path",
            "kb/sources/files/docs",
            "--category",
            "product_doc",
            "--scenario",
            "tech_design",
            "--json",
        ],
    )
    assert res2.exit_code == 0, res2.output

    res_list = runner.invoke(app, ["--root", str(ws), "source", "list", "--json"])
    assert res_list.exit_code == 0
    list_data = json.loads(res_list.output)["data"]["sources"]
    assert len(list_data) == 2
    assert list_data[0]["source_id"] == "core-git"
    assert list_data[0]["source_type"] == "git"

    res_status = runner.invoke(app, ["--root", str(ws), "source", "status", "--json"])
    assert res_status.exit_code == 0
    st_data = json.loads(res_status.output)["data"]["sources"]
    assert len(st_data) == 2
    assert "fetched_commit_sha" in st_data[0]
    assert "processed_commit_sha" in st_data[0]
    assert st_data[0]["pending_count"] == 0
    assert st_data[0]["failed_count"] == 0
    assert st_data[0]["unsupported_count"] == 0

    # Reject embedded credentials in URL
    res_bad = runner.invoke(
        app,
        [
            "--root",
            str(ws),
            "--json",
            "source",
            "add",
            "--id",
            "bad-git",
            "--type",
            "git",
            "--url",
            "https://user:secretpass@example.com/repo.git",
        ],
    )
    assert res_bad.exit_code == 1
    assert json.loads(res_bad.output)["errors"][0]["code"] == "PLAINTEXT_SECRET_FORBIDDEN"
