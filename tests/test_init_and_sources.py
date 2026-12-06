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


def test_init_releases_only_agent_skills_and_updates_agents_md(tmp_path: Path) -> None:
    ws = tmp_path / "ws-skills"
    ws.mkdir()
    # Pre-existing user AGENTS.md and unrelated skill must be preserved
    (ws / "AGENTS.md").write_text("# My Repo Rules\n\nKeep code clean.\n", encoding="utf-8")
    unrelated = ws / ".agents" / "skills" / "openspec-explore"
    unrelated.mkdir(parents=True)
    (unrelated / "SKILL.md").write_text("# Custom OpenSpec Skill\n", encoding="utf-8")

    res = runner.invoke(app, ["init", "--dir", str(ws), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)["data"]
    assert data["agents_md"] == "appended"

    released_dirs = {p.name for p in (ws / ".agents" / "skills").iterdir() if p.is_dir()}
    assert released_dirs == {
        "openspec-explore",
        "kb-analyze",
        "kb-browse",
        "kb-codegraph",
        "kb-expand",
        "kb-fetch",
        "kb-search",
    }
    # Internal governance and extraction skills must NEVER be released
    for forbidden in ("gov-sync", "gov-ingest", "extract-project-knowledge", "verify-source-evidence"):
        assert not (ws / ".agents" / "skills" / forbidden).exists()

    agents_text = (ws / "AGENTS.md").read_text(encoding="utf-8")
    assert "# My Repo Rules" in agents_text
    assert "Keep code clean." in agents_text
    assert "<!-- KB-CLI:START -->" in agents_text
    assert "<!-- KB-CLI:END -->" in agents_text

    # Simulate stale skill & stale managed block, then run `kb-cli skills update`
    (ws / ".agents" / "skills" / "kb-search" / "SKILL.md").write_text("stale content", encoding="utf-8")
    (ws / "AGENTS.md").write_text(
        "# My Repo Rules\n\n<!-- KB-CLI:START -->\nOLD\n<!-- KB-CLI:END -->\n\nTail note.\n",
        encoding="utf-8",
    )

    upd = runner.invoke(app, ["--root", str(ws), "skills", "update", "--json"])
    assert upd.exit_code == 0, upd.output
    upd_data = json.loads(upd.output)["data"]
    assert ".agents/skills/kb-search/SKILL.md" in upd_data["updated"]
    assert upd_data["agents_md"] == "updated"
    assert (ws / ".agents" / "skills" / "kb-search" / "SKILL.md").read_text(encoding="utf-8") != "stale content"
    updated_agents = (ws / "AGENTS.md").read_text(encoding="utf-8")
    assert "# My Repo Rules" in updated_agents
    assert "Tail note." in updated_agents
    assert "OLD" not in updated_agents
    assert "kb-analyze" in updated_agents
    assert (unrelated / "SKILL.md").read_text(encoding="utf-8") == "# Custom OpenSpec Skill\n"


def test_init_no_skills_flag(tmp_path: Path) -> None:
    ws = tmp_path / "ws-noskills"
    res = runner.invoke(app, ["init", "--dir", str(ws), "--no-skills", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)["data"]
    assert data["skills"] is None
    assert data["agents_md"] is None
    assert not (ws / ".agents").exists()
    assert not (ws / "AGENTS.md").exists()


def test_sync_state_store_legacy_conversion_and_recovery_priority(tmp_path: Path) -> None:
    from kb_cli.core.pipeline.sources import SyncStateStore
    from kb_cli.core.pipeline.sync import sync_sources

    ws = tmp_path / "ws-legacy"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0

    src_dir = ws / "kb" / "sources" / "files" / "up"
    src_dir.mkdir(parents=True)
    (src_dir / "guide.md").write_text("# Guide\n\nBody.\n", encoding="utf-8")

    # Add an upload source and verify source_type: "upload" is preserved
    assert runner.invoke(
        app,
        ["--root", str(ws), "source", "add", "--id", "up-src", "--type", "upload", "--path", "kb/sources/files/up", "--category", "product_doc", "--scenario", "tech_design", "--glob", "**/*"],
    ).exit_code == 0

    # Write legacy flat items with is_split_parent and parent_source_key
    legacy_state = {
        "version": "1.1",
        "sources": {
            "up-src": {
                "source_type": "upload",
                "items": {
                    "up-src:book.xlsx": {
                        "source_key": "up-src:book.xlsx",
                        "doc_id": "up-src-book-xlsx-0001",
                        "raw_path": str(src_dir / "book.xlsx"),
                        "rel_path": "book.xlsx",
                        "category": "product_doc",
                        "scenario": "data_dictionary",
                        "content_hash": "sha256:abc",
                        "status": "done",
                        "is_split_parent": True,
                    },
                    "up-src:book.xlsx::sheet1": {
                        "source_key": "up-src:book.xlsx::sheet1",
                        "parent_source_key": "up-src:book.xlsx",
                        "doc_id": "up-src-book-s1",
                        "raw_path": str(src_dir / "book.xlsx"),
                        "rel_path": "book.xlsx",
                        "category": "product_doc",
                        "scenario": "data_dictionary",
                        "content_hash": "sha256:s1",
                        "status": "committing",
                    },
                    "up-src:guide.md": {
                        "source_key": "up-src:guide.md",
                        "doc_id": "up-src-guide-md-0002",
                        "raw_path": str(src_dir / "guide.md"),
                        "rel_path": "guide.md",
                        "category": "product_doc",
                        "scenario": "tech_design",
                        "content_hash": "sha256:guide",
                        "status": "committing",
                    },
                },
            }
        },
    }
    state_path = ws / "kb" / "sources" / "sync-state.json"
    state_path.write_text(json.dumps(legacy_state), encoding="utf-8")

    store = SyncStateStore.load(ws)
    files = store.data["sources"]["up-src"]["files"]
    assert "items" not in store.data["sources"]["up-src"]
    assert files["up-src:book.xlsx"]["units"]["sheet1"]["doc_id"] == "up-src-book-s1"
    assert files["up-src:book.xlsx"]["units"]["sheet1"]["status"] == "committing"
    assert files["up-src:guide.md"]["units"]["_default"]["doc_id"] == "up-src-guide-md-0002"
    store.save()

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert "items" not in persisted["sources"]["up-src"]
    assert "files" in persisted["sources"]["up-src"]

    # committing record must NOT be skipped by sync_sources (recovery priority)
    rep = sync_sources(ws, source_id="up-src", defer_doc_writes=True)
    assert rep["sources"][0]["source_type"] == "upload"
    assert rep["sources"][0]["queued"] >= 1


def test_split_unit_pipeline_version_bump_and_full_refresh(tmp_path: Path) -> None:
    import openpyxl
    import yaml

    ws = tmp_path / "ws-split-pver"
    assert runner.invoke(app, ["init", "--dir", str(ws)]).exit_code == 0
    src_dir = ws / "kb" / "sources" / "files" / "dict"
    src_dir.mkdir(parents=True)
    xlsx_path = src_dir / "tables.xlsx"
    wb = openpyxl.Workbook()
    s1 = wb.active
    s1.title = "Users"
    s1.append(["Field", "Type"])
    s1.append(["id", "INT"])
    s2 = wb.create_sheet("Orders")
    s2.append(["Field", "Type"])
    s2.append(["order_id", "BIGINT"])
    wb.save(xlsx_path)

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "dict",
                "source_type": "local_dir",
                "path": "kb/sources/files/dict",
                "path_mappings": [{"glob": "**/*.xlsx", "category": "product_doc", "scenario": "data_dictionary"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")

    r1 = json.loads(runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"]).output)["data"]
    assert r1["ingest"]["processed"] == 2
    state1 = json.loads((ws / "kb" / "sources" / "sync-state.json").read_text(encoding="utf-8"))
    units1 = next(iter(state1["sources"]["dict"]["files"].values()))["units"]
    doc_ids_before = {k: v["doc_id"] for k, v in units1.items()}

    # Bump pipeline_version via template edit without touching xlsx bytes
    tpl = ws / "rules" / "templates" / "doc_product.md"
    tpl.write_text(tpl.read_text(encoding="utf-8") + "\n<!-- v2 -->\n", encoding="utf-8")
    r2 = json.loads(runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--json"]).output)["data"]
    assert r2["sync"]["total_queued"] == 1
    assert r2["ingest"]["processed"] == 2
    assert r2["ingest"]["skipped_units"] == 0

    state2 = json.loads((ws / "kb" / "sources" / "sync-state.json").read_text(encoding="utf-8"))
    units2 = next(iter(state2["sources"]["dict"]["files"].values()))["units"]
    assert {k: v["doc_id"] for k, v in units2.items()} == doc_ids_before

    # --full on unchanged bytes and unchanged pipeline_version also reprocesses all units and preserves doc_ids
    r3 = json.loads(runner.invoke(app, ["--root", str(ws), "pipeline", "run", "--all", "--full", "--json"]).output)["data"]
    assert r3["ingest"]["processed"] == 2
    assert r3["ingest"]["skipped_units"] == 0
    state3 = json.loads((ws / "kb" / "sources" / "sync-state.json").read_text(encoding="utf-8"))
    units3 = next(iter(state3["sources"]["dict"]["files"].values()))["units"]
    assert {k: v["doc_id"] for k, v in units3.items()} == doc_ids_before
