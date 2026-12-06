"""Regression tests for the shared read-only query surface."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.db import open_index_db
from kb_cli.core.doc_utils import sha256_file
from kb_cli.web.app import create_app

runner = CliRunner()


def _cli(root: Path, *args: str, exit_code: int = 0) -> dict[str, Any]:
    result = runner.invoke(app, ["--root", str(root), "--json", *args])
    assert result.exit_code == exit_code, result.output
    return json.loads(result.stdout)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace #1"
    _cli(root, "init", "--dir", str(root))
    sources = root / "kb" / "sources"
    files = sources / "files" / "fixtures"
    files.mkdir(parents=True)
    (files / "guide.md").write_text("# Guide\n\nA literal -trace-marker.\n", encoding="utf-8")
    (files / "probe.py").write_text("def probe():\n    return 42\n", encoding="utf-8")
    (sources / "registry.yaml").write_text(yaml.safe_dump({
        "version": "1.1",
        "sources": [{
            "source_id": "fixtures",
            "source_type": "local_dir",
            "path": "kb/sources/files/fixtures",
            "path_mappings": [
                {"glob": "**/*.md", "category": "product_doc", "scenario": "tech_design"},
                {"glob": "**/*.py", "category": "code", "scenario": "python"},
            ],
        }],
    }), encoding="utf-8")
    _cli(root, "pipeline", "run", "--all")
    return root


def test_query_inputs_and_archive_boundary(workspace: Path) -> None:
    hits = _cli(workspace, "search", "--", "-trace-marker")["data"]["hits"]
    assert any("-trace-marker" in hit["snippet"] for hit in hits)
    assert _cli(workspace, "fetch", "*", exit_code=1)["errors"][0]["code"] == "DOC_NOT_FOUND"

    meta_path = next((workspace / "kb" / "docs" / "code").glob("*/*/doc.meta.json"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    doc_id = meta_path.parent.name
    assert "return 42" in _cli(workspace, "fetch", doc_id, "--file", "raw")["data"]["content"]

    archived = workspace / "kb" / "sources" / "archive" / "probe.py"
    archived.parent.mkdir(exist_ok=True)
    archived.write_text("ARCHIVE_ONLY_MARKER\n", encoding="utf-8")
    meta["source"]["raw_path"] = str(archived)
    meta["source"]["content_hash"] = sha256_file(archived)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    assert _cli(workspace, "search", "ARCHIVE_ONLY_MARKER")["data"]["hits"] == []
    error = _cli(workspace, "fetch", doc_id, "--file", "raw", exit_code=1)["errors"][0]
    assert error["code"] == "FILE_NOT_FOUND"


def test_query_does_not_migrate_index(workspace: Path) -> None:
    index = workspace / "kb" / "index" / "index.sqlite"
    with sqlite3.connect(index) as conn:
        conn.execute("DROP TABLE doc_reference_deps")
    assert _cli(workspace, "browse", exit_code=1)["errors"][0]["code"] == "INDEX_NOT_READY"
    assert not _cli(workspace, "tags", "facets")["data"]["index_ready"]
    with sqlite3.connect(index) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'doc_reference_deps'").fetchone() is None
    _cli(workspace, "index")
    assert _cli(workspace, "browse")["data"]["docs"]


def test_mcp_tools_match_cli_over_stdio(workspace: Path) -> None:
    pytest.importorskip("mcp")
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    state_path = workspace / "kb" / "sources" / "sync-state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["sources"]["fixtures"]["last_error"] = "Fixture sync issue"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    hit = _cli(workspace, "search", "--", "-trace-marker")["data"]["hits"][0]
    doc_id = hit["doc_id"]
    revision = hit["revision"]
    code_doc = _cli(workspace, "browse", "--category", "code")["data"]["docs"][0]["doc_id"]
    with TestClient(create_app(workspace)) as http:
        added = http.post("/api/knowledge/edges", json={
            "source_doc_id": doc_id,
            "target_doc_id": code_doc,
            "predicate": "depends_on",
            "action": "add",
            "expected_revision": revision,
        })
        assert added.status_code == 200, added.text
        rejected = http.post("/api/knowledge/edges", json={
            "edge_id": added.json()["edge_id"],
            "predicate": "depends_on",
            "action": "reject",
            "expected_revision": added.json()["revision"],
            "reason": "MCP fixture rejection",
        })
        assert rejected.status_code == 200, rejected.text
        revision = http.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]
    cases = [
        ("kb_browse", {"category": "code", "include_symbols": True}, ["browse", "--category", "code", "--include-symbols"], 0),
        ("kb_search", {"query": "-trace-marker", "top_k": 2}, ["search", "--top-k", "2", "--", "-trace-marker"], 0),
        ("kb_graph", {"node_id": f"doc:{doc_id}"}, ["graph", f"doc:{doc_id}"], 0),
        ("kb_graph", {"node_id": f"doc:{doc_id}", "origins": "metadata"}, ["graph", f"doc:{doc_id}", "--origin", "metadata"], 0),
        # An unknown enum is an error, never an empty graph, over MCP as well.
        ("kb_graph", {"node_id": f"doc:{doc_id}", "direction": "sideways"}, ["graph", f"doc:{doc_id}", "--direction", "sideways"], 1),
        # A path query hit its budget of one path: the code document declares a single symbol.
        ("kb_graph", {"node_id": f"doc:{code_doc}", "depth": 2, "budget": 1}, ["graph", f"doc:{code_doc}", "--depth", "2", "--budget", "1"], 0),
        ("kb_fetch", {"doc_id": doc_id, "revision": revision, "lines": "1-2"}, ["fetch", doc_id, "--revision", str(revision), "--lines", "1-2"], 0),
        ("kb_expand", {"doc_id": doc_id, "direction": "in"}, ["expand", doc_id, "--direction", "in"], 0),
        ("kb_expand", {"doc_id": doc_id, "direction": "out"}, ["expand", doc_id, "--direction", "out"], 0),
        ("kb_expand", {"doc_id": doc_id, "direction": "out", "include_rejected": True}, ["expand", doc_id, "--direction", "out", "--include-rejected"], 0),
        ("kb_codegraph", {"query": "probe", "lang": "python"}, ["codegraph", "probe", "--lang", "python"], 0),
        ("kb_tags_list", {}, ["tags", "list"], 0),
        ("kb_tags_facets", {"exclude_needs_review": True}, ["tags", "facets", "--exclude-needs-review"], 0),
        ("kb_source_status", {"source_id": "fixtures"}, ["source", "status", "--source", "fixtures"], 0),
        ("kb_search", {"query": "NO_SUCH_MARKER"}, ["search", "NO_SUCH_MARKER"], 0),
        ("kb_fetch", {"doc_id": doc_id, "revision": revision + 1}, ["fetch", doc_id, "--revision", str(revision + 1)], 1),
    ]
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "kb_cli.cli", "--root", str(workspace), "mcp"],
    )

    async def check() -> None:
        with anyio.fail_after(30):
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert tools.keys() == {name for name, _, _, _ in cases}
                search = tools["kb_search"].inputSchema
                assert search["required"] == ["query"]
                assert search["properties"]["top_k"]["default"] == 10
                assert search["properties"]["regex"]["type"] == "boolean"
                assert "root_opt" not in search["properties"]
                assert "json_opt" not in search["properties"]

                for name, arguments, cli_args, exit_code in cases:
                    expected = _cli(workspace, *cli_args, exit_code=exit_code)
                    assert expected["degraded_sources"][0]["source_id"] == "fixtures"
                    result = await client.call_tool(name, arguments)
                    assert result.isError == (exit_code != 0), result
                    assert result.structuredContent == expected
                    assert json.loads(result.content[0].text) == expected

                paths = await client.call_tool("kb_graph", {"node_id": f"doc:{code_doc}", "depth": 2, "budget": 1})
                assert paths.structuredContent["data"]["truncated"] is True
                assert [len(path["edges"]) for path in paths.structuredContent["data"]["paths"]] == [1]

                override = await client.call_tool("kb_browse", {"root_opt": str(workspace.parent)})
                assert override.isError
                assert "Additional properties" in override.content[0].text

    anyio.run(check)


def test_mcp_graph_reports_pending_legacy_projection(workspace: Path) -> None:
    pytest.importorskip("mcp")
    import anyio
    from fastapi.testclient import TestClient
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    doc_id = _cli(workspace, "browse")["data"]["docs"][0]["doc_id"]
    index_path = workspace / "kb" / "index" / "index.sqlite"
    with sqlite3.connect(index_path) as conn:
        conn.execute("DROP TABLE graph_evidence")
        conn.execute("DROP TABLE graph_edges")
        conn.execute("DROP TABLE graph_nodes")
        conn.execute("DELETE FROM index_meta WHERE key='graph_projection_state'")

    # Document detail performs the supported exclusive schema migration, leaving the projection pending.
    with TestClient(create_app(workspace)) as http:
        assert http.get(f"/api/docs/{doc_id}").status_code == 200
    params = StdioServerParameters(command=sys.executable, args=["-m", "kb_cli.cli", "--root", str(workspace), "mcp"])

    async def check() -> None:
        with anyio.fail_after(30):
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                result = await client.call_tool("kb_graph", {"node_id": f"doc:{doc_id}"})
                assert result.isError
                payload = json.loads(result.content[0].text)
                assert payload["errors"][0]["code"] == "GRAPH_PROJECTION_PENDING"
                assert "kb-cli index" in payload["errors"][0]["message"]

    anyio.run(check)
