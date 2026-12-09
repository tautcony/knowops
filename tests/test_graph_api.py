"""Tests for the relationship / AST visualization API."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.cli import app as cli_app
from kb_cli.core.config import init_workspace
from kb_cli.core.doc_utils import find_doc_dir, make_doc_id, normalize_source_key
from kb_cli.core.envelope import EXIT_ERROR, KBError
from kb_cli.core.lock import workspace_lock
from kb_cli.core.pipeline.runner import process_sync_chunk, run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.core.pipeline.sync import sync_sources
from kb_cli.core.search.index import run_index
from kb_cli.core.search.knowledge_graph import (
    load_edge_reviews,
    migrate_legacy_edge_reviews,
    read_edge_reviews,
    save_edge_review,
    stable_edge_id,
    validate_graph_query,
)
from kb_cli.core.search.markdown_links import markdown_link_targets
from kb_cli.web.app import create_app


def _setup_workspace(tmp_path: Path) -> tuple[Path, list[str]]:
    ws = tmp_path / "ws"
    init_workspace(ws)
    src_dir = tmp_path / "docs"
    src_dir.mkdir()
    (src_dir / "alpha.md").write_text("# Alpha\n\nAlpha references Beta.\n", encoding="utf-8")
    (src_dir / "beta.md").write_text("# Beta\n\nBeta is referenced by Alpha.\n", encoding="utf-8")
    add_source(
        ws,
        source_id="local-docs",
        source_type="local_dir",
        path=str(src_dir),
        category="product_doc",
        scenario="requirement_spec",
    )
    run_pipeline(ws, source_id="local-docs")
    meta_files = sorted((ws / "kb" / "docs").glob("*/*/*/doc.meta.json"))
    assert len(meta_files) == 2
    return ws, [json.loads(path.read_text(encoding="utf-8"))["doc_id"] for path in meta_files]


def _client(ws: Path, tmp_path: Path) -> TestClient:
    return TestClient(create_app(ws, static_dir=tmp_path / "static"))


def _doc_revision(client: TestClient, doc_id: str) -> int:
    return client.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]


def _unpack_edges(payload: dict) -> list[dict]:
    nodes = payload["nodes"]
    edge_types = payload["edge_types"]
    edge_origins = payload["edge_origins"]
    return [
        {
            "source": nodes[row[0]]["id"],
            "target": nodes[row[1]]["id"],
            "type": edge_types[row[2]],
            "scope": "doc" if row[3] == 0 else "code",
            "origin": edge_origins[row[4]],
            "readonly": edge_origins[row[4]] != "metadata",
        }
        for row in payload["edges"]
    ]


def test_markdown_link_destinations_are_resolved_individually() -> None:
    body = (
        "[Inline](../guides/install.md#section)\n\n"
        "[Root](/guides/config.md)\n\n"
        "[Reference][guide]\n\n"
        "[guide]: <../guides/Target Guide_v2.md>\n"
    )
    assert markdown_link_targets(body, "notes/origin.md") == [
        "guides/Target Guide_v2.md",
        "guides/config.md",
        "guides/install.md",
    ]


@pytest.mark.parametrize("source_type", ["local_dir", "git"])
def test_markdown_document_links_appear_in_details_graph_and_expand(
    tmp_path: Path, source_type: str
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    source = tmp_path / "source"
    (source / "notes").mkdir(parents=True)
    (source / ".guides").mkdir()
    target_name = ".guides/Target Guide_v2.md"
    (source / target_name).write_text("# Target\n\n## Install\n\nInstallation instructions.\n", encoding="utf-8")
    (source / "other.md").write_text("# Other\n\nUnrelated document.\n", encoding="utf-8")
    (source / "notes/origin.md").write_text(
        "# Origin\n\n"
        "[Install](../.guides/Target%20Guide_v2.md?view=1#install)\n\n"
        "[From source root](/.guides/Target%20Guide_v2.md)\n\n"
        "[Reference style][guide]\n\n"
        "[guide]: <../.guides/Target Guide_v2.md>\n\n"
        "![Image](../other.md)\n\n"
        "`[Inline code](../other.md)`\n\n"
        "```md\n[Fenced code](../other.md)\n```\n\n"
        "[External](https://example.test/other.md)\n\n"
        "[Outside source](../../other.md)\n\n"
        "[Same doc](origin.md) and [same section](#origin)\n",
        encoding="utf-8",
    )
    if source_type == "git":
        subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(
            [
                "git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Add linked documents",
            ],
            check=True,
        )
    add_source(
        ws, source_id="docs", source_type=source_type, path=str(source),
        category="product_doc", scenario="requirement_spec",
    )
    run_pipeline(ws, source_id="docs")
    origin_id = make_doc_id(normalize_source_key("docs", "notes/origin.md", source_type))
    target_id = make_doc_id(normalize_source_key("docs", target_name, source_type))
    client = _client(ws, tmp_path)
    origin = client.get(f"/api/docs/{origin_id}").json()
    target = client.get(f"/api/docs/{target_id}").json()

    assert origin["meta"]["relations"] == []
    relation = {"relation_type": "references", "resolution": "resolved", "origin": "markdown", "readonly": True, "note": None}
    outgoing = origin["relations"]["outgoing"]
    incoming = target["relations"]["incoming"]
    assert len(outgoing) == len(incoming) == 1
    assert outgoing[0]["target_doc_id"] == target_id
    assert {key: outgoing[0][key] for key in relation} == relation
    assert {key: incoming[0][key] for key in relation} == relation
    assert incoming[0]["edge_id"] == outgoing[0]["edge_id"]
    assert outgoing[0]["effective_state"] == incoming[0]["effective_state"] == "active"

    graph = client.get("/api/graph", params={"scope": "docs"}).json()
    edges = _unpack_edges(graph)
    assert len(edges) == 1
    edge = edges[0]
    assert (edge["source"], edge["target"], edge["type"]) == (f"doc:{origin_id}", f"doc:{target_id}", "references")
    assert (edge["origin"], edge["readonly"]) == ("markdown", True)
    result = CliRunner().invoke(app, ["--root", str(ws), "expand", target_id, "--direction", "in", "--json"])
    assert result.exit_code == 0, result.output
    expanded = json.loads(result.output)["data"]["explicit_relations"]
    assert [(row["target_doc_id"], row["direction"], row["relation_origin"]) for row in expanded] == [
        (origin_id, "in", "markdown")
    ]


def test_markdown_edges_follow_target_and_body_changes_without_overwriting_metadata(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    source = tmp_path / "source"
    source.mkdir()
    origin_file = source / "origin.md"
    target_file = source / "target.md"
    origin_id = make_doc_id("docs:origin.md")
    target_key = "docs:target.md"
    target_id = make_doc_id(target_key)
    origin_file.write_text("# Origin\n\n[Target](target.md).\n", encoding="utf-8")
    add_source(
        ws, source_id="docs", source_type="local_dir", path=str(source),
        category="product_doc", scenario="requirement_spec",
    )
    run_pipeline(ws, source_id="docs")
    client = _client(ws, tmp_path)

    def outgoing() -> list[dict[str, object]]:
        response = client.get(f"/api/docs/{origin_id}")
        assert response.status_code == 200, response.text
        return response.json()["relations"]["outgoing"]

    def update_doc(doc_id: str, **changes: str) -> None:
        path = f"/api/docs/{doc_id}"
        doc = client.get(path).json()
        response = client.put(path, json={"expected_revision": doc["meta"]["governance"]["revision"], **changes})
        assert response.status_code == 200, response.text

    def assert_body_edge() -> None:
        assert [(edge["effective_state"], edge["resolution"], edge["origin"], edge["readonly"]) for edge in outgoing()] == [
            ("active", "resolved", "markdown", True)
        ]

    assert outgoing() == []
    target_file.write_text("# Target\n\nInstallation guide for the project.\n", encoding="utf-8")
    sync_sources(ws, source_id="docs")
    process_sync_chunk(ws, source_id="docs", source_keys=[target_key])
    assert run_index(ws, doc_id=target_id)["indexed_docs"] == 1
    assert_body_edge()

    source_revision = client.get(f"/api/docs/{origin_id}").json()["meta"]["governance"]["revision"]
    manual = client.post(
        "/api/knowledge/edges",
        json={
            "source_doc_id": origin_id,
            "target_doc_id": target_id,
            "predicate": "references",
            "action": "add",
            "note": "manual",
            "expected_revision": source_revision,
        },
    )
    assert manual.status_code == 200, manual.text
    manual_edges = outgoing()
    assert [{key: manual_edges[0][key] for key in ("target_doc_id", "relation_type", "effective_state", "origin", "readonly", "note")}] == [{
        "target_doc_id": target_id, "relation_type": "references", "effective_state": "active",
        "origin": "metadata", "readonly": False, "note": "manual",
    }]
    # Deleting a mixed (metadata + markdown) edge removes the metadata relation and excludes the edge.
    removed = client.post(
        "/api/knowledge/edges",
        json={
            "edge_id": manual.json()["edge_id"],
            "predicate": "references",
            "action": "delete",
            "expected_revision": manual.json()["revision"],
        },
    )
    assert removed.status_code == 200, removed.text
    assert outgoing() == []
    assert client.get("/api/graph", params={"scope": "docs"}).json()["edges"] == []
    repeated = client.post(
        "/api/knowledge/edges",
        json={
            "edge_id": manual.json()["edge_id"],
            "predicate": "references",
            "action": "delete",
            "expected_revision": removed.json()["revision"],
        },
    )
    assert repeated.status_code == 200
    assert repeated.json()["revision"] == removed.json()["revision"]
    assert outgoing() == []
    run_index(ws, rebuild=True)
    assert outgoing() == []

    # Remove the exclusion and verify markdown link tracking when target is deleted/restored/edited.
    (ws / "kb" / "edge-reviews.json").unlink()
    run_index(ws, rebuild=True)
    assert_body_edge()

    target_file.unlink()
    run_pipeline(ws, source_id="docs")
    assert outgoing() == []
    target_file.write_text("# Target\n\nA restored installation guide.\n", encoding="utf-8")
    run_pipeline(ws, source_id="docs")
    update_doc(target_id, status="draft")
    assert_body_edge()

    update_doc(origin_id, content=f"# Origin\n\n[Record](/docs/{target_id}#section).\n")
    assert_body_edge()
    update_doc(origin_id, content="# Origin\n\nEdited to remove the document link.\n")
    assert outgoing() == []
    run_index(ws, rebuild=True)
    assert outgoing() == []


def test_graph_document_identity_survives_git_rename_and_split_paths_are_distinct(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "origin.md").write_text("# Origin\n\n[Target](target.md).\n", encoding="utf-8")
    (repo / "target.md").write_text("# Target\n\nStable target text.\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false", "commit", "-qm", "Initial docs"], check=True)
    add_source(ws, source_id="docs", source_type="git", path=str(repo), category="product_doc", scenario="requirement_spec")
    run_pipeline(ws, source_id="docs")
    target_id = make_doc_id("docs:target.md")
    client = _client(ws, tmp_path)
    before = client.get("/api/knowledge/edges", params={"node_id": f"doc:{make_doc_id('docs:origin.md')}", "direction": "out"}).json()["edges"]
    assert len(before) == 1
    edge_id = before[0]["edge_id"]

    subprocess.run(["git", "-C", str(repo), "mv", "target.md", "renamed-target.md"], check=True)
    (repo / "origin.md").write_text("# Origin\n\n[Target](renamed-target.md).\n", encoding="utf-8")
    (repo / "split-target.md").write_text("# Target\n\nStable target text.\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false", "commit", "-qm", "Rename and split target"], check=True)
    run_pipeline(ws, source_id="docs")

    metadata = [json.loads(path.read_text(encoding="utf-8")) for path in (ws / "kb" / "docs").glob("*/*/*/doc.meta.json")]
    renamed = next(item for item in metadata if item["source"]["source_key"] == "docs:renamed-target.md")
    split = next(item for item in metadata if item["source"]["source_key"] == "docs:split-target.md")
    assert renamed["doc_id"] == target_id
    assert split["doc_id"] != target_id
    assert split["doc_id"] == make_doc_id("docs:split-target.md")
    after = client.get("/api/knowledge/edges", params={"node_id": f"doc:{make_doc_id('docs:origin.md')}", "direction": "out"}).json()["edges"]
    assert len(after) == 1
    assert after[0]["edge_id"] == edge_id
    assert after[0]["target_node_id"] == f"doc:{target_id}"
    assert after[0]["evidence"][0]["locator"]["target"] == "renamed-target.md"


def test_unified_graph_preserves_occurrences_editorial_evidence_and_rebuild(tmp_path: Path) -> None:
    ws = tmp_path / "versioned-ws"
    init_workspace(ws)
    source = tmp_path / "versioned-source"
    source.mkdir()
    origin_file = source / "origin.md"
    target_file = source / "target.md"
    origin_file.write_text("# Origin\n\n[First](target.md)\n\n[Second](target.md)\n", encoding="utf-8")
    target_file.write_text("# Target\n\nTarget details.\n", encoding="utf-8")
    add_source(ws, source_id="docs", source_type="local_dir", path=str(source), category="product_doc", scenario="requirement_spec")
    run_pipeline(ws, source_id="docs")
    origin_id = make_doc_id("docs:origin.md")
    target_id = make_doc_id("docs:target.md")
    client = _client(ws, tmp_path)

    first = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"})
    assert first.status_code == 200, first.text
    first_data = first.json()
    assert len(first_data["edges"]) == 1
    edge = first_data["edges"][0]
    assert edge["effective_state"] == "active"
    assert edge["origins"] == ["markdown"]
    assert len(edge["evidence"]) == 2
    assert {item["locator"]["line"] for item in edge["evidence"]} == {4, 6}
    assert first_data["node_version"]["content_revision"] == "1"

    narrowed = client.get("/api/search", params={
        "q": "Origin", "related_to": target_id, "relation_type": "references",
        "relation_origin": "markdown", "relation_direction": "in",
    })
    assert narrowed.status_code == 200, narrowed.text
    search_data = narrowed.json()
    assert [hit["doc_id"] for hit in search_data["hits"]] == [origin_id]
    assert search_data["hits"][0]["relationship_paths"][0]["edges"][0]["evidence"]

    created = client.post("/api/knowledge/edges", json={
        "source_doc_id": origin_id, "target_doc_id": target_id, "predicate": "references",
        "action": "add", "note": "Reviewed context", "reason": "Clarify dependency",
        "expected_revision": _doc_revision(client, origin_id),
    })
    assert created.status_code == 200, created.text
    second = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"}).json()
    edge = second["edges"][0]
    assert set(edge["origins"]) == {"markdown", "metadata"}
    assert {item["origin"] for item in edge["evidence"]} == {"markdown", "metadata"}
    editorial = next(item for item in edge["evidence"] if item["origin"] == "metadata")
    assert editorial["note"] == "Reviewed context"

    edited = client.post("/api/knowledge/edges", json={
        "source_doc_id": origin_id, "target_doc_id": target_id, "predicate": "references",
        "action": "edit", "note": "Clarified context", "reason": "Improve explanation",
        "expected_revision": created.json()["revision"],
    })
    assert edited.status_code == 200, edited.text
    edited_data = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"}).json()
    assert edited_data["edges"][0]["note"] == "Clarified context"

    deleted = client.post("/api/knowledge/edges", json={
        "source_doc_id": origin_id, "target_doc_id": target_id, "predicate": "references",
        "action": "delete", "reason": "Editorial support removed",
        "expected_revision": edited.json()["revision"],
    })
    assert deleted.status_code == 200, deleted.text
    third = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"}).json()
    assert third["edges"] == []

    (ws / "kb" / "index" / "index.sqlite").unlink()
    run_index(ws, rebuild=True)
    rebuilt = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out", "effective_state": "rejected"}).json()
    assert rebuilt["edges"][0]["edge_id"] == edge["edge_id"]
    assert len(rebuilt["edges"][0]["evidence"]) == 2


def test_add_edit_delete_lifecycle_and_validation(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references",
        "action": "add", "note": "Initial relationship", "reason": "Initial proposal",
        "expected_revision": _doc_revision(client, source_id),
    })
    assert added.status_code == 200, added.text
    active = client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()
    assert len(active["edges"]) == 1
    assert active["edges"][0]["effective_state"] == "active"

    updated = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references",
        "action": "edit", "note": "Updated note", "reason": "Clarify",
        "expected_revision": added.json()["revision"],
    })
    assert updated.status_code == 200, updated.text
    assert client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"][0]["note"] == "Updated note"

    run_index(ws, rebuild=True)
    rebuilt = client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()
    assert rebuilt["edges"][0]["evidence"][0]["note"] == "Updated note"

    deleted = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references",
        "action": "delete", "reason": "Evidence does not support this link",
        "expected_revision": updated.json()["revision"],
    })
    assert deleted.status_code == 200, deleted.text
    assert client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"] == []
    source_meta = client.get(f"/api/docs/{source_id}").json()["meta"]
    assert source_meta.get("relations", []) == []
    validation = CliRunner().invoke(app, ["--root", str(ws), "validate", "--strict", "--json"])
    assert validation.exit_code == 0, validation.output


def test_legacy_doc_relations_endpoint_and_review_actions_retired(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    assert client.post(
        f"/api/docs/{source_id}/relations",
        json={"target_doc_id": target_id, "relation_type": "references", "expected_revision": 1},
    ).status_code in (404, 405)
    for retired_action in ("confirm", "reject", "withdraw", "restore"):
        resp = client.post("/api/knowledge/edges", json={
            "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on",
            "expected_revision": 1, "action": retired_action,
        })
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "INVALID_ACTION"


def test_graph_publishes_scoped_entities_and_adopted_extraction_evidence(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    source_dir = next((ws / "kb" / "docs").glob(f"*/*/{source_id}"))
    meta_path = source_dir / "doc.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["entities"] = ["T_PAYMENTS.ACCOUNT", "AUTH_CLOCK_SKEW_SEC"]
    meta["extraction"] = {"last_applied": {"references": [{"doc_id": target_id, "base_fingerprint": "base-fingerprint-1"}]}}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run_index(ws, doc_id=source_id)

    client = _client(ws, tmp_path)
    graph = client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()
    assert any(edge["predicate"] == "mentions" and edge["target_node_id"] == "entity:table:local-docs:T_PAYMENTS.ACCOUNT" for edge in graph["edges"])
    entity_edge = next(edge for edge in graph["edges"] if edge["predicate"] == "mentions" and edge["target_node_id"] == "entity:table:local-docs:T_PAYMENTS.ACCOUNT")
    assert entity_edge["effective_state"] == "active"
    deleted = client.post("/api/knowledge/edges", json={
        "edge_id": entity_edge["edge_id"], "predicate": "mentions",
        "action": "delete", "expected_revision": _doc_revision(client, source_id),
    })
    assert deleted.status_code == 200, deleted.text
    remaining = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "direction": "out",
    }).json()["edges"]
    assert all(edge["edge_id"] != entity_edge["edge_id"] for edge in remaining)
    extraction = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "direction": "out", "origin": "extraction",
    }).json()["edges"]
    assert len(extraction) == 1
    assert extraction[0]["target_node_id"] == f"doc:{target_id}"
    assert extraction[0]["evidence"][0]["source_revision"] == "base-fingerprint-1"
    from kb_cli.core.extraction.references import reference_dependency_problems
    stale_reference = reference_dependency_problems(ws, [{"doc_id": target_id, "base_fingerprint": "base-fingerprint-1"}])
    assert stale_reference[0]["reason"] == "fingerprint_mismatch"


def test_code_symbol_edge_can_be_reviewed_by_canonical_edge_id(tmp_path: Path) -> None:
    ws = tmp_path / "code-ws"
    init_workspace(ws)
    source = tmp_path / "code-source"
    source.mkdir()
    (source / "Service.java").write_text(
        "package sample; public class Service { public void run() { helper(); } public void helper() {} }\n",
        encoding="utf-8",
    )
    add_source(ws, source_id="code", source_type="local_dir", path=str(source), category="code", scenario="java")
    run_pipeline(ws, source_id="code")
    code_doc = json.loads(next((ws / "kb" / "docs").glob("*/*/*/doc.meta.json")).read_text(encoding="utf-8"))["doc_id"]
    client = _client(ws, tmp_path)
    declarations = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{code_doc}", "direction": "out", "predicate": "declares",
    }).json()["edges"]
    assert declarations
    edge = declarations[0]
    assert edge["effective_state"] == "active"

    rejected = client.post("/api/knowledge/edges", json={
        "edge_id": edge["edge_id"], "predicate": "declares", "action": "delete",
        "expected_revision": _doc_revision(client, code_doc), "reason": "Not a useful declaration",
    })
    assert rejected.status_code == 200, rejected.text
    graph = client.get("/api/graph", params={"scope": "all"}).json()
    assert f"doc:{code_doc}" in {node["id"] for node in graph["nodes"]}
    assert edge["target_node_id"] in {node["id"] for node in graph["nodes"]}
    assert (edge["source_node_id"], edge["target_node_id"], edge["predicate"]) not in {
        (item["source"], item["target"], item["type"]) for item in _unpack_edges(graph)
    }


def test_doc_detail_filters_rejected_ast_import_supports(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    source = tmp_path / "polyglot"
    source.mkdir()
    (source / "Origin.py").write_text("import pkg.One\nimport pkg.Two\n", encoding="utf-8")
    (source / "Target.java").write_text("package pkg; class One {} class Two {}\n", encoding="utf-8")
    add_source(ws, source_id="python", source_type="local_dir", path=str(source), category="code", scenario="python", glob="**/*.py")
    add_source(ws, source_id="java", source_type="local_dir", path=str(source), category="code", scenario="java", glob="**/*.java")
    run_pipeline(ws, source_id="python")
    run_pipeline(ws, source_id="java")
    origin_id = make_doc_id(normalize_source_key("python", "Origin.py", "local_dir"))
    target_id = make_doc_id(normalize_source_key("java", "Target.java", "local_dir"))
    client = _client(ws, tmp_path)

    with sqlite3.connect(ws / "kb" / "index" / "index.sqlite") as conn:
        support_ids = [
            row[0]
            for row in conn.execute(
                """
                SELECT ge.edge_id
                FROM code_edges e
                JOIN code_symbols ss ON e.source_symbol_id=ss.symbol_id
                JOIN code_symbols ts ON e.target_symbol_id=ts.symbol_id
                JOIN graph_edges ge ON ge.source_node_id=('sym:' || e.source_symbol_id)
                  AND ge.target_node_id=('sym:' || e.target_symbol_id) AND ge.predicate=e.edge_type
                WHERE ss.doc_id=? AND ts.doc_id=? AND e.edge_type='imports' AND e.resolution_status='resolved'
                ORDER BY ge.edge_id
                """,
                (origin_id, target_id),
            )
        ]
    assert len(support_ids) == 2

    def reject(edge_id: str, reason: str) -> None:
        response = client.post("/api/knowledge/edges", json={"edge_id": edge_id, "predicate": "imports", "action": "delete", "reason": reason})
        assert response.status_code == 200, response.text

    reject(support_ids[0], "First Java import rejected")
    partially_rejected = client.get(f"/api/docs/{origin_id}").json()["relations"]["outgoing"]
    aggregate = next(row for row in partially_rejected if row["target_doc_id"] == target_id and row["relation_type"] == "imports")
    assert aggregate["effective_state"] == "active"
    assert set(aggregate["edge_ids"]) == {support_ids[1]}

    reject(support_ids[1], "Second Java import rejected")
    default_relations = client.get(f"/api/docs/{origin_id}").json()["relations"]["outgoing"]
    assert not any(row.get("target_doc_id") == target_id and row.get("relation_type") == "imports" for row in default_relations)
    explicit_relations = client.get(f"/api/docs/{origin_id}", params={"include_rejected": "true"}).json()["relations"]["outgoing"]
    rejected_aggregate = next(row for row in explicit_relations if row.get("target_doc_id") == target_id and row.get("relation_type") == "imports")
    assert rejected_aggregate["effective_state"] == "rejected"
    assert rejected_aggregate["reason"] == "First Java import rejected; Second Java import rejected"


def test_legacy_doc_relations_table_triggers_index_rebuild_required(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    with sqlite3.connect(ws / "kb" / "index" / "index.sqlite") as conn:
        conn.execute("CREATE TABLE doc_relations (source_doc_id TEXT)")
    client = _client(ws, tmp_path)
    resp = client.get("/api/graph", params={"scope": "docs"})
    assert resp.status_code in (400, 409, 503)
    assert resp.json()["detail"]["code"] == "INDEX_REBUILD_REQUIRED"


def test_graph_api_returns_empty_payload_without_index(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    client = _client(ws, tmp_path)

    resp = client.get("/api/graph")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["index_ready"] is False
    assert payload["nodes"] == []
    assert payload["edges"] == []


def test_graph_api_aggregates_doc_relations_and_stats(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    client = _client(ws, tmp_path)
    source_id, target_id = doc_ids[0], doc_ids[1]

    created = client.post(
        "/api/knowledge/edges",
        json={"source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references", "action": "add", "note": "manual", "expected_revision": _doc_revision(client, source_id)},
    )
    assert created.status_code == 200

    payload = client.get("/api/graph", params={"scope": "docs"}).json()

    assert payload["index_ready"] is True
    assert {node["id"] for node in payload["nodes"]} == {f"doc:{source_id}", f"doc:{target_id}"}
    edges = _unpack_edges(payload)
    assert len(edges) == 1
    edge = edges[0]
    assert edge["source"] == f"doc:{source_id}"
    assert edge["target"] == f"doc:{target_id}"
    assert edge["type"] == "references"
    assert edge["scope"] == "doc"
    assert (edge["origin"], edge["readonly"]) == ("metadata", False)
    assert payload["stats"]["doc_edges"] == 1
    assert payload["stats"]["total_nodes"] == 2

    node = next(item for item in payload["nodes"] if item["id"] == f"doc:{source_id}")
    assert node["degree"] == 1
    assert node["meta"]["doc_id"] == source_id
    assert payload["facets"]["relation_types"] == ["references"]


def test_graph_api_filters_by_query_and_relation_type(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    client = _client(ws, tmp_path)
    client.post(
        "/api/knowledge/edges",
        json={"source_doc_id": doc_ids[0], "target_doc_id": doc_ids[1], "predicate": "references", "action": "add", "expected_revision": _doc_revision(client, doc_ids[0])},
    )

    searched = client.get("/api/graph", params={"scope": "docs", "q": "referenced by"}).json()
    assert [node["label"] for node in searched["nodes"]] == ["Beta"]

    filtered = client.get("/api/graph", params={"scope": "docs", "relation_types": "depends_on"}).json()
    assert filtered["edges"] == []
    assert filtered["stats"]["node_count"] == 2

    code_scope = client.get("/api/graph", params={"scope": "code"}).json()
    assert code_scope["nodes"] == []
    assert code_scope["stats"]["symbol_nodes"] == 0


def test_graph_api_rejects_invalid_scope(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = _client(ws, tmp_path)

    resp = client.get("/api/graph", params={"scope": "bogus"})

    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "INVALID_SCOPE"


def test_auto_materializes_shared_entity_draft_relations_and_respects_delete(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    doc_a, doc_b = doc_ids[0], doc_ids[1]
    for did in (doc_a, doc_b):
        ddir = next((ws / "kb" / "docs").glob(f"*/*/{did}"))
        meta = json.loads((ddir / "doc.meta.json").read_text(encoding="utf-8"))
        meta["entities"] = ["OrderSettlementEngine"]
        (ddir / "doc.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    run_index(ws, rebuild=True)
    client = _client(ws, tmp_path)
    payload = client.get("/api/graph", params={"scope": "docs"}).json()
    edges = _unpack_edges(payload)
    assert len(edges) >= 1
    assert all(edge["origin"] == "inferred" and edge["readonly"] for edge in edges)

    # Delete B -> A and verify it stays excluded (not resurrected by single-doc index or rebuild)
    del_resp = client.post(
        "/api/knowledge/edges",
        json={
            "source_doc_id": doc_b,
            "target_doc_id": doc_a,
            "predicate": "references",
            "action": "delete",
            "expected_revision": _doc_revision(client, doc_b),
        },
    )
    assert del_resp.status_code == 200
    after = client.get("/api/graph", params={"scope": "docs"}).json()
    after_edges = _unpack_edges(after)
    assert len(after_edges) == 1
    assert after_edges[0]["source"] == f"doc:{doc_a}"
    run_index(ws, rebuild=True)
    after_rebuild = client.get("/api/graph", params={"scope": "docs"}).json()
    after_rebuild_edges = _unpack_edges(after_rebuild)
    assert len(after_rebuild_edges) == 1
    assert after_rebuild_edges[0]["source"] == f"doc:{doc_a}"


def test_extraction_suggested_relations_validate_and_apply_as_draft(tmp_path: Path) -> None:
    from kb_cli.core.extraction.validator import validate_candidate
    from kb_cli.core.extraction.publication import _apply_suggested_relations

    ws, doc_ids = _setup_workspace(tmp_path)
    candidate = {
        "schema_version": "1.0",
        "suggested_tags": [],
        "suggested_relations": [
            {"type": "depends_on", "target_doc_id": doc_ids[1], "note": "Requires Beta config"}
        ],
        "items": [
            {
                "kind": "fact",
                "title": "Alpha rule",
                "content": "Alpha depends on Beta.",
                "evidences": [{"input_id": "primary", "start_line": 1, "end_line": 1, "quote": "Alpha"}],
            }
        ],
    }
    errors = validate_candidate(candidate, {"primary": ["Alpha"]})
    assert errors == []

    ddir = next((ws / "kb" / "docs").glob(f"*/*/{doc_ids[0]}"))
    meta_path = ddir / "doc.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    added = _apply_suggested_relations(ws, doc_ids[0], meta, candidate)
    assert added == 1
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run_index(ws, doc_id=doc_ids[0], rebuild=False)

    client = _client(ws, tmp_path)
    payload = client.get("/api/graph", params={"scope": "docs"}).json()
    edges = _unpack_edges(payload)
    assert len(edges) == 1
    assert edges[0]["type"] == "depends_on"


def _linked_workspace(tmp_path: Path, files: dict[str, str]) -> tuple[Path, TestClient, dict[str, str]]:
    ws = tmp_path / "ws"
    init_workspace(ws)
    source = tmp_path / "source"
    source.mkdir()
    for name, text in files.items():
        (source / name).write_text(text, encoding="utf-8")
    add_source(
        ws, source_id="docs", source_type="local_dir", path=str(source),
        category="product_doc", scenario="requirement_spec",
    )
    run_pipeline(ws, source_id="docs")
    return ws, _client(ws, tmp_path), {name: make_doc_id(f"docs:{name}") for name in files}


def test_graph_projection_pending_contract_and_recovery(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [B](b.md).\n",
        "b.md": "# B\n\nBeta content.\n",
    })
    a, b = ids["a.md"], ids["b.md"]

    db_path = ws / "kb" / "index" / "index.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE index_meta SET value='pending' WHERE key='graph_projection_state'")

    detail = client.get(f"/api/docs/{a}")
    assert detail.status_code == 200, detail.text
    detail_data = detail.json()
    assert detail_data["relations_status"] == "projection_pending"
    assert detail_data["relations"] == {"outgoing": [], "incoming": []}

    cli_graph = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{a}", "--json"])
    assert cli_graph.exit_code == 1
    assert json.loads(cli_graph.output)["errors"][0]["code"] == "GRAPH_PROJECTION_PENDING"
    cli_expand = CliRunner().invoke(app, ["--root", str(ws), "expand", a, "--json"])
    assert cli_expand.exit_code == 1
    assert json.loads(cli_expand.output)["errors"][0]["code"] == "GRAPH_PROJECTION_PENDING"
    cli_search = CliRunner().invoke(app, ["--root", str(ws), "search", "Beta", "--related-to", a, "--json"])
    assert cli_search.exit_code == 1
    assert json.loads(cli_search.output)["errors"][0]["code"] == "GRAPH_PROJECTION_PENDING"

    for path, params in (
        ("/api/graph", {"scope": "docs"}),
        ("/api/knowledge/edges", {"node_id": f"doc:{a}"}),
        ("/api/knowledge/paths", {"start_node_id": f"doc:{a}"}),
    ):
        response = client.get(path, params=params)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "GRAPH_PROJECTION_PENDING"
        assert "kb-cli index" in response.json()["detail"]["message"]

    mut = client.post("/api/knowledge/edges", json={
        "edge_id": stable_edge_id(a, "references", b), "predicate": "references",
        "action": "delete", "expected_revision": _doc_revision(client, a),
    })
    assert mut.status_code == 200, mut.text
    recovered = client.get(f"/api/docs/{a}").json()
    assert recovered["relations_status"] == "ready"
    assert recovered["relations"]["outgoing"] == []
    ready_graph = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{a}", "--effective-state", "rejected", "--json"])
    assert ready_graph.exit_code == 0, ready_graph.output
    assert [row["predicate"] for row in json.loads(ready_graph.output)["data"]["edges"]] == ["references"]


def test_genuinely_projected_empty_graph_is_ready(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {"a.md": "# A\n\nNo relationships.\n"})
    with sqlite3.connect(ws / "kb" / "index" / "index.sqlite") as conn:
        assert conn.execute("SELECT value FROM index_meta WHERE key='graph_projection_state'").fetchone() == ("ready",)
    response = client.get("/api/knowledge/edges", params={"node_id": f"doc:{ids['a.md']}"})
    assert response.status_code == 200
    assert response.json()["edges"] == []


def _markdown_edges(ws: Path) -> dict[tuple[str, str], int]:
    """Map every Markdown link edge to its rowid, so a delete-and-reinsert is visible."""
    conn = sqlite3.connect(ws / "kb" / "index" / "index.sqlite")
    try:
        return {
            (source[4:], target[4:]): rowid
            for rowid, source, target in conn.execute(
                """
                SELECT ge.rowid, ge.source_node_id, ge.target_node_id
                FROM graph_edges ge
                JOIN graph_evidence ev ON ev.edge_id = ge.edge_id
                WHERE ev.origin = 'markdown'
                  AND ge.source_node_id LIKE 'doc:%'
                  AND ge.target_node_id LIKE 'doc:%'
                """
            )
        }
    finally:
        conn.close()


def _indexed_doc(ws: Path, doc_id: str) -> tuple[int, str]:
    conn = sqlite3.connect(ws / "kb" / "index" / "index.sqlite")
    try:
        row = conn.execute("SELECT revision, content_hash FROM docs_meta WHERE doc_id = ?", (doc_id,)).fetchone()
        return row[0], row[1]
    finally:
        conn.close()


def test_single_doc_index_survives_markdown_edges_owned_by_other_docs(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [C](c.md).\n\nline-a\n",
        "b.md": "# B\n\nSee [C](c.md).\n\nline-b\n",
        "d.md": "# D\n\nSee [C](c.md).\n\nline-d\n",
        "c.md": "# C\n\nC content.\n",
    })
    a, b, c, d = (ids[name] for name in ("a.md", "b.md", "c.md", "d.md"))
    edges = _markdown_edges(ws)
    assert set(edges) == {(a, c), (b, c), (d, c)}
    indexed_before = _indexed_doc(ws, d)

    # Saving d re-indexes d alone while a and b keep Markdown edges of their own.
    response = client.put(f"/api/docs/{d}", json={"expected_revision": 1, "content": "# D\n\nSee [C](c.md).\n\nEDITED-BY-USER\n"})

    assert response.status_code == 200, response.text
    assert response.json()["revision"] == 2
    indexed_revision, indexed_hash = _indexed_doc(ws, d)
    assert indexed_revision == 2
    assert indexed_hash == indexed_before[1]
    assert _markdown_edges(ws).keys() == edges.keys()

    # The same scoped run through the CLI stays healthy and reports no warning. It
    # rebuilds a's own rows but must leave the other documents' rows untouched.
    before_cli = _markdown_edges(ws)
    result = CliRunner().invoke(app, ["--root", str(ws), "index", "--doc", a, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["warnings"] == []
    after_cli = _markdown_edges(ws)
    assert after_cli.keys() == before_cli.keys()
    assert after_cli[(b, c)] == edges[(b, c)]
    assert after_cli[(d, c)] == before_cli[(d, c)]


def test_single_doc_index_removes_stale_markdown_edges_and_keeps_valid_ones(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [C](c.md).\n",
        "b.md": "# B\n\nSee [C](c.md).\n",
        "d.md": "# D\n\nSee [C](c.md).\n",
        "c.md": "# C\n\nC content.\n",
        "e.md": "# E\n\nSee [F](f.md).\n",
        "f.md": "# F\n\nF content.\n",
    })
    c, e, f = ids["c.md"], ids["e.md"], ids["f.md"]
    edges = _markdown_edges(ws)
    assert set(edges) == {(ids["a.md"], c), (ids["b.md"], c), (ids["d.md"], c), (e, f)}

    # Deprecating the shared target invalidates three links in one scoped index run.
    response = client.put(f"/api/docs/{c}", json={"expected_revision": 1, "status": "deprecated"})

    assert response.status_code == 200, response.text
    after = _markdown_edges(ws)
    assert set(after) == {(e, f)}
    assert client.get(f"/api/docs/{ids['a.md']}").json()["relations"]["outgoing"] == []
    assert [row["target_doc_id"] for row in client.get(f"/api/docs/{e}").json()["relations"]["outgoing"]] == [f]


def test_knowledge_edge_mutation_rejects_stale_or_missing_revision(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    edge = {"source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on"}
    revision = _doc_revision(client, source_id)

    added = client.post("/api/knowledge/edges", json={**edge, "action": "add", "note": "from tab 2", "expected_revision": revision})

    assert added.status_code == 200, added.text
    assert added.json()["revision"] == revision + 1 == _doc_revision(client, source_id)

    # Tab 1 still holds the revision it loaded before tab 2 wrote.
    stale = client.post("/api/knowledge/edges", json={**edge, "action": "edit", "note": "STALE note from tab 1", "expected_revision": revision})
    assert stale.status_code == 409
    assert stale.json()["detail"] == {
        "code": "REVISION_MISMATCH", "message": "The document changed since it was read.", "current_revision": revision + 1,
    }
    negative = client.post("/api/knowledge/edges", json={**edge, "action": "edit", "note": "no revision", "expected_revision": -5})
    assert negative.status_code == 409
    assert negative.json()["detail"]["current_revision"] == revision + 1
    stored = [{"type": "depends_on", "target_doc_id": target_id, "note": "from tab 2"}]
    meta = client.get(f"/api/docs/{source_id}").json()["meta"]
    assert meta["relations"] == stored
    assert meta["governance"]["revision"] == revision + 1

    # Delete decisions are versioned by the source document as well.
    stale_del = client.post("/api/knowledge/edges", json={**edge, "action": "delete", "reason": "stale", "expected_revision": revision})
    assert stale_del.status_code == 409
    assert stale_del.json()["detail"]["code"] == "REVISION_MISMATCH"
    assert not (ws / ".kb-cli" / "edge-reviews.json").exists()

    missing = client.post("/api/knowledge/edges", json={**edge, "action": "edit", "note": "no revision at all"})
    assert missing.status_code == 422
    assert missing.json()["detail"]["code"] == "REVISION_REQUIRED"
    assert client.get(f"/api/docs/{source_id}").json()["meta"]["relations"] == stored


def test_knowledge_edge_without_document_source_needs_no_revision(tmp_path: Path) -> None:
    ws = tmp_path / "code-ws"
    init_workspace(ws)
    source = tmp_path / "code-source"
    source.mkdir()
    (source / "Service.java").write_text(
        "package sample; public class Service { public void run() { helper(); } public void helper() {} }\n",
        encoding="utf-8",
    )
    add_source(ws, source_id="code", source_type="local_dir", path=str(source), category="code", scenario="java")
    run_pipeline(ws, source_id="code")
    client = _client(ws, tmp_path)
    calls = client.get("/api/knowledge/edges", params={"predicate": "calls"}).json()["edges"]
    assert calls
    assert all(edge["source_node_id"].startswith("sym:") and edge["target_node_id"].startswith("sym:") for edge in calls)
    assert all(edge["source_revision"] is None for edge in calls)

    deleted = client.post("/api/knowledge/edges", json={"edge_id": calls[0]["edge_id"], "predicate": "calls", "action": "delete", "reason": "noise"})

    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["revision"] is None
    rejected = client.get("/api/knowledge/edges", params={"predicate": "calls", "effective_state": "rejected"}).json()["edges"]
    assert [edge["edge_id"] for edge in rejected] == [calls[0]["edge_id"]]


def test_knowledge_edges_report_source_document_revision_for_incoming_edges(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on",
        "action": "add", "expected_revision": _doc_revision(client, source_id),
    })
    assert added.status_code == 200, added.text

    # The graph page holds the selected (target) node only, never the source document.
    incoming = client.get("/api/knowledge/edges", params={"node_id": f"doc:{target_id}"}).json()
    assert incoming["node_version"]["node_id"] == f"doc:{target_id}"
    assert [(edge["edge_id"], edge["source_node_id"], edge["source_revision"]) for edge in incoming["edges"]] == [
        (added.json()["edge_id"], f"doc:{source_id}", added.json()["revision"])
    ]

    # The mutation compares against doc.meta.json, so a projection left behind by a
    # failed index refresh must not hand the client an unusable version.
    meta_path = find_doc_dir(ws, source_id) / "doc.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["governance"]["revision"] = 7
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    lagging = client.get("/api/knowledge/edges", params={"node_id": f"doc:{target_id}"}).json()
    assert lagging["edges"][0]["source_revision"] == 7
    retried = client.post("/api/knowledge/edges", json={
        "edge_id": added.json()["edge_id"], "predicate": "depends_on",
        "action": "delete", "expected_revision": lagging["edges"][0]["source_revision"],
    })
    assert retried.status_code == 200, retried.text


def test_knowledge_edge_mutation_without_index_reports_not_ready(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    index_path = ws / "kb" / "index" / "index.sqlite"
    index_path.unlink()
    client = _client(ws, tmp_path)
    body = {"source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on", "action": "add", "expected_revision": 1}

    response = client.post("/api/knowledge/edges", json=body)

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "INDEX_NOT_READY"
    assert not index_path.exists()

    # Once the index has been built, the very same request goes through.
    assert CliRunner().invoke(app, ["--root", str(ws), "index", "--json"]).exit_code == 0
    retried = client.post("/api/knowledge/edges", json=body)
    assert retried.status_code == 200, retried.text
    assert retried.json()["revision"] == 2


def test_edge_review_loader_distinguishes_missing_and_damaged_files(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    reviews = tmp_path / ".kb-cli" / "edge-reviews.json"
    assert load_edge_reviews(tmp_path) == {}
    reviews.parent.mkdir(parents=True)

    # Empty, truncated, and well-formed JSON of the wrong shape are all unusable.
    for damaged in (b"", b'{"edge_', b"[1, 2]", b'{"edge_a": "confirmed"}'):
        reviews.write_bytes(damaged)
        with pytest.raises(KBError) as excinfo:
            load_edge_reviews(tmp_path)
        assert excinfo.value.code == "EDGE_REVIEWS_CORRUPT"
        assert excinfo.value.exit_code == EXIT_ERROR
        assert reviews.read_bytes() == damaged

    reviews.write_text(json.dumps({"edge_a": {"review_state": "confirmed"}}), encoding="utf-8")
    assert load_edge_reviews(tmp_path) == {"edge_a": {"review_state": "confirmed"}}


def test_edge_review_selection_is_read_only_and_canonical_first(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    canonical = tmp_path / "kb" / "edge-reviews.json"
    legacy = tmp_path / ".kb-cli" / "edge-reviews.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({"edge_legacy": {"review_state": "rejected"}}), encoding="utf-8")

    reviews, warning = read_edge_reviews(tmp_path)

    assert warning is None
    assert reviews == {"edge_legacy": {"review_state": "rejected"}}
    assert not canonical.exists()
    assert legacy.exists()

    canonical.write_text(json.dumps({"edge_canonical": {"review_state": "confirmed"}}), encoding="utf-8")
    legacy_bytes = legacy.read_bytes()
    reviews, warning = read_edge_reviews(tmp_path)
    assert warning is None
    assert reviews == {"edge_canonical": {"review_state": "confirmed"}}
    assert legacy.read_bytes() == legacy_bytes


def test_index_migrates_legacy_reviews_and_rebuild_preserves_decisions(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    edge_id = stable_edge_id(doc_ids[0], "depends_on", doc_ids[1])
    legacy = ws / ".kb-cli" / "edge-reviews.json"
    canonical = ws / "kb" / "edge-reviews.json"
    client = _client(ws, tmp_path)
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_ids[0], "target_doc_id": doc_ids[1], "predicate": "depends_on",
        "action": "add", "expected_revision": _doc_revision(client, doc_ids[0]),
    })
    assert added.status_code == 200, added.text
    decision = {"review_state": "rejected", "actor": {"name": "alice"}, "reason": "shared", "updated_at": "2026-01-01T00:00:00Z"}
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({edge_id: decision}), encoding="utf-8")

    indexed = CliRunner().invoke(app, ["--root", str(ws), "index", "--json"])

    assert indexed.exit_code == 0, indexed.output
    assert json.loads(canonical.read_text(encoding="utf-8")) == {edge_id: decision}
    assert not legacy.exists()
    assert not list(canonical.parent.glob("*.tmp"))

    rebuilt = CliRunner().invoke(app, ["--root", str(ws), "index", "--rebuild", "--json"])
    assert rebuilt.exit_code == 0, rebuilt.output
    assert json.loads(canonical.read_text(encoding="utf-8")) == {edge_id: decision}
    edge = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{doc_ids[0]}", "effective_state": "any",
    }).json()["edges"][0]
    assert edge["effective_state"] == "rejected"


def test_review_write_migrates_legacy_map_before_adding_decision(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    legacy = tmp_path / ".kb-cli" / "edge-reviews.json"
    canonical = tmp_path / "kb" / "edge-reviews.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    original = {"edge_old": {"review_state": "confirmed", "reason": "kept"}}
    legacy.write_text(json.dumps(original), encoding="utf-8")

    entry = save_edge_review(
        tmp_path,
        "edge_new",
        review_state="rejected",
        actor={"actor_id": "reviewer-a", "actor_kind": "test"},
        reason="new decision",
    )

    stored = json.loads(canonical.read_text(encoding="utf-8"))
    assert stored["edge_old"] == original["edge_old"]
    assert stored["edge_new"] == entry
    assert not legacy.exists()


def test_shared_review_decision_survives_clone_pull_and_rebuild(tmp_path: Path) -> None:
    ws_a, client_a, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [B](b.md).\n",
        "b.md": "# B\n\nBeta content.\n",
    })
    source_id, target_id = ids["a.md"], ids["b.md"]
    edge_id = stable_edge_id(source_id, "references", target_id)

    origin = tmp_path / "origin.git"
    ws_b = tmp_path / "clone-b"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(ws_a)], check=True)
    subprocess.run(["git", "-C", str(ws_a), "add", "-A"], check=True)
    subprocess.run([
        "git", "-C", str(ws_a), "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Initial knowledge base",
    ], check=True)
    subprocess.run(["git", "-C", str(ws_a), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(ws_a), "push", "-u", "origin", "main"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(ws_b)], check=True)
    init_workspace(ws_b)
    client_b = _client(ws_b, tmp_path)
    indexed_b = CliRunner().invoke(app, ["--root", str(ws_b), "index", "--json"])
    assert indexed_b.exit_code == 0, indexed_b.output

    rejected = client_a.post("/api/knowledge/edges", json={
        "edge_id": edge_id,
        "predicate": "references",
        "action": "delete",
        "reason": "shared clone decision",
        "expected_revision": _doc_revision(client_a, source_id),
    })
    assert rejected.status_code == 200, rejected.text
    decision = json.loads((ws_a / "kb" / "edge-reviews.json").read_text(encoding="utf-8"))[edge_id]
    assert decision["reason"] == "shared clone decision"
    subprocess.run(["git", "-C", str(ws_a), "add", "kb/edge-reviews.json"], check=True)
    subprocess.run([
        "git", "-C", str(ws_a), "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Reject shared relationship",
    ], check=True)
    subprocess.run(["git", "-C", str(ws_a), "push"], check=True, capture_output=True, text=True)

    subprocess.run(["git", "-C", str(ws_b), "pull", "--ff-only"], check=True, capture_output=True, text=True)
    indexed_b = CliRunner().invoke(app, ["--root", str(ws_b), "index", "--json"])
    assert indexed_b.exit_code == 0, indexed_b.output
    edge = client_b.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "effective_state": "rejected",
    }).json()["edges"][0]
    assert edge["edge_id"] == edge_id
    assert edge["effective_state"] == "rejected"
    assert edge["actor"] == decision["actor"]
    assert edge["updated_at"] == decision["updated_at"]
    assert edge["reason"] == decision["reason"]

    rebuilt_b = CliRunner().invoke(app, ["--root", str(ws_b), "index", "--rebuild", "--json"])
    assert rebuilt_b.exit_code == 0, rebuilt_b.output
    rebuilt_edge = client_b.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "effective_state": "rejected",
    }).json()["edges"][0]
    assert rebuilt_edge["edge_id"] == edge_id
    assert rebuilt_edge["actor"] == decision["actor"]
    assert rebuilt_edge["updated_at"] == decision["updated_at"]
    assert rebuilt_edge["reason"] == decision["reason"]


def test_saved_edge_review_actor_and_time_survive_index_rebuild(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nAlpha content.\n",
        "b.md": "# B\n\nBeta content.\n",
    })
    source_id, target_id = ids["a.md"], ids["b.md"]
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id,
        "target_doc_id": target_id,
        "predicate": "depends_on",
        "action": "add",
        "expected_revision": _doc_revision(client, source_id),
    })
    assert added.status_code == 200, added.text
    edge_id = added.json()["edge_id"]
    actor = {"actor_id": "reviewer-42", "actor_kind": "test"}

    with workspace_lock(ws, exclusive=True):
        saved = save_edge_review(
            ws,
            edge_id,
            review_state="confirmed",
            actor=actor,
            reason="verified before rebuild",
        )
    decisions_before = json.loads((ws / "kb" / "edge-reviews.json").read_text(encoding="utf-8"))
    assert decisions_before[edge_id] == saved
    assert saved["actor"] == actor
    assert isinstance(saved["updated_at"], str) and saved["updated_at"]

    rebuilt = CliRunner().invoke(app, ["--root", str(ws), "index", "--rebuild", "--json"])
    assert rebuilt.exit_code == 0, rebuilt.output

    edge_result = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}",
        "effective_state": "any",
    })
    assert edge_result.status_code == 200, edge_result.text
    edge = next(item for item in edge_result.json()["edges"] if item["edge_id"] == edge_id)
    assert edge["review_state"] == "confirmed"
    assert edge["actor"] == saved["actor"]
    assert edge["updated_at"] == saved["updated_at"]
    assert edge["reason"] == saved["reason"]
    assert json.loads((ws / "kb" / "edge-reviews.json").read_text(encoding="utf-8")) == decisions_before


def test_corrupt_legacy_reviews_are_never_migrated_or_overwritten(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    legacy = tmp_path / ".kb-cli" / "edge-reviews.json"
    canonical = tmp_path / "kb" / "edge-reviews.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b'{"edge_')

    migrate_legacy_edge_reviews(tmp_path)

    assert not canonical.exists()
    assert legacy.read_bytes() == b'{"edge_'
    assert read_edge_reviews(tmp_path)[1].startswith(".kb-cli/edge-reviews.json could not be read (")
    with pytest.raises(KBError) as excinfo:
        save_edge_review(
            tmp_path,
            "edge_new",
            review_state="confirmed",
            actor={"actor_id": "test", "actor_kind": "test"},
        )
    assert excinfo.value.code == "EDGE_REVIEWS_CORRUPT"
    assert legacy.read_bytes() == b'{"edge_'
    assert (tmp_path / ".kb-cli" / "edge-reviews.corrupt.json").read_bytes() == b'{"edge_'

    directory = tmp_path / ".kb-cli" / "edge-reviews-directory.json"
    directory.mkdir()
    (tmp_path / ".kb-cli" / "edge-reviews.json").rename(directory / "edge-reviews.json")
    (tmp_path / ".kb-cli" / "edge-reviews.json").mkdir()
    migrate_legacy_edge_reviews(tmp_path)
    assert not canonical.exists()


def test_canonical_review_file_is_not_ignored_by_init(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    result = subprocess.run(
        ["git", "-C", str(tmp_path), "check-ignore", "kb/edge-reviews.json"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout + result.stderr


def test_corrupt_edge_reviews_are_never_overwritten(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    edge = {"source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on"}
    added = client.post("/api/knowledge/edges", json={**edge, "action": "add", "expected_revision": _doc_revision(client, source_id)})
    assert added.status_code == 200, added.text
    reviews = ws / "kb" / "edge-reviews.json"
    legacy = ws / ".kb-cli" / "edge-reviews.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({"edge_legacy": {"review_state": "confirmed"}}), encoding="utf-8")
    reviews.write_bytes(b'{"edge_')
    revision = _doc_revision(client, source_id)

    response = client.post("/api/knowledge/edges", json={**edge, "action": "delete", "reason": "late decision", "expected_revision": revision})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "EDGE_REVIEWS_CORRUPT"
    assert response.json()["detail"]["path"] == str(reviews)
    assert reviews.read_bytes() == b'{"edge_'
    assert json.loads(legacy.read_text(encoding="utf-8")) == {"edge_legacy": {"review_state": "confirmed"}}
    # A copy is kept for manual repair, and the metadata write was not left half-applied.
    assert (ws / ".kb-cli" / "edge-reviews.corrupt.json").read_bytes() == b'{"edge_'
    assert _doc_revision(client, source_id) == revision
    # A stale revision must not hide the blocker that needs manual repair.
    stale = client.post("/api/knowledge/edges", json={**edge, "action": "delete", "expected_revision": revision - 1})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "EDGE_REVIEWS_CORRUPT"


def test_corrupt_canonical_review_backup_creates_local_directory(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    reviews = tmp_path / "kb" / "edge-reviews.json"
    reviews.write_bytes(b"invalid")

    with pytest.raises(KBError) as excinfo:
        load_edge_reviews(tmp_path)

    assert excinfo.value.code == "EDGE_REVIEWS_CORRUPT"
    assert (tmp_path / ".kb-cli" / "edge-reviews.corrupt.json").read_bytes() == b"invalid"


def test_index_reports_corrupt_edge_reviews_instead_of_failing(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [B](b.md).\n",
        "b.md": "# B\n\nBeta content.\n",
    })
    source_id, target_id = ids["a.md"], ids["b.md"]
    edge = {"source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references"}
    response = client.post("/api/knowledge/edges", json={**edge, "action": "delete", "expected_revision": _doc_revision(client, source_id)})
    assert response.status_code == 200, response.text
    reviews = ws / "kb" / "edge-reviews.json"
    healthy = reviews.read_bytes()
    reviews.write_bytes(b'{"edge_')
    outgoing = {"node_id": f"doc:{source_id}"}

    result = CliRunner().invoke(app, ["--root", str(ws), "index", "--rebuild", "--json"])
    graph = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{source_id}", "--json"])

    assert result.exit_code == 0, result.output
    envelope = json.loads(result.output)
    assert len(envelope["warnings"]) == 1
    warning = envelope["warnings"][0]
    assert warning.startswith("kb/edge-reviews.json could not be read (")
    assert warning.endswith("); stored review decisions were ignored")
    assert "warnings" not in envelope["data"]
    assert json.loads(graph.output)["warnings"] == [warning]
    # Decisions are ignored rather than fatal: the rejected edge is back until the file is repaired.
    ignored = client.get("/api/knowledge/edges", params=outgoing).json()
    assert [item["effective_state"] for item in ignored["edges"]] == ["active"]
    assert ignored["warnings"] == [warning]
    assert client.get("/api/graph", params={"scope": "docs"}).json()["warnings"] == [warning]
    assert reviews.read_bytes() == b'{"edge_'

    reviews.write_bytes(healthy)
    repaired = CliRunner().invoke(app, ["--root", str(ws), "index", "--rebuild", "--json"])
    assert json.loads(repaired.output)["warnings"] == []
    assert client.get("/api/knowledge/edges", params=outgoing).json()["warnings"] == []


_INVALID_GRAPH_FILTERS = [
    (["--direction", "sideways"], "INVALID_RELATION_DIRECTION"),
    (["--effective-state", "foo"], "INVALID_EFFECTIVE_STATE"),
    (["--since", "not-a-date"], "INVALID_TIMESTAMP"),
    (["--until", "later"], "INVALID_TIMESTAMP"),
    (["--depth", "2", "--direction", "bogus"], "INVALID_RELATION_DIRECTION"),
    # A path query does not read the time filters; a bad one is still reported.
    (["--depth", "2", "--since", "not-a-date"], "INVALID_TIMESTAMP"),
]


@pytest.mark.parametrize("options,code", _INVALID_GRAPH_FILTERS)
def test_graph_rejects_invalid_filters_instead_of_answering_empty(tmp_path: Path, options: list[str], code: str) -> None:
    ws, _client, ids = _linked_workspace(tmp_path, {"a.md": "# A\n\nSee [C](c.md).\n", "c.md": "# C\n\nC content.\n"})
    result = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{ids['a.md']}", *options, "--json"])

    assert result.exit_code == 1, result.output
    envelope = json.loads(result.output)
    assert envelope["ok"] is False
    assert [error["code"] for error in envelope["errors"]] == [code]
    assert "edges" not in envelope["data"] and "paths" not in envelope["data"]


@pytest.mark.parametrize(
    "params,code",
    [
        ({"direction": "sideways"}, "INVALID_RELATION_DIRECTION"),
        ({"effective_state": "foo"}, "INVALID_EFFECTIVE_STATE"),
        ({"since": "not-a-date"}, "INVALID_TIMESTAMP"),
        ({"until": "not-a-date"}, "INVALID_TIMESTAMP"),
    ],
)
def test_knowledge_edges_rejects_invalid_filters(tmp_path: Path, params: dict[str, str], code: str) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {"a.md": "# A\n\nSee [C](c.md).\n", "c.md": "# C\n\nC content.\n"})

    response = client.get("/api/knowledge/edges", params={"node_id": f"doc:{ids['a.md']}", **params})

    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == code


def test_knowledge_paths_rejects_invalid_direction(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {"a.md": "# A\n\nSee [C](c.md).\n", "c.md": "# C\n\nC content.\n"})

    response = client.get("/api/knowledge/paths", params={"start_node_id": f"doc:{ids['a.md']}", "direction": "bogus"})

    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "INVALID_RELATION_DIRECTION"


def test_graph_time_filters_accept_iso_8601_spellings(tmp_path: Path) -> None:
    assert validate_graph_query(direction="out", since="2026-01-02 03:04:05", until="2026-01-02T11:04:05+08:00") == (
        "2026-01-02T03:04:05Z", "2026-01-02T03:04:05Z",
    )
    ws, _client, ids = _linked_workspace(tmp_path, {"a.md": "# A\n\nSee [C](c.md).\n", "c.md": "# C\n\nC content.\n"})

    def edge_count(*options: str) -> int:
        result = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{ids['a.md']}", *options, "--json"])
        assert result.exit_code == 0, result.output
        return len(json.loads(result.output)["data"]["edges"])

    # `updated_at` is compared as text, so every spelling of the same instant has to agree.
    assert [edge_count("--since", value) for value in ("2000-01-01", "2000-01-01T00:00:00Z", "2000-01-01 08:00:00+08:00")] == [1, 1, 1]
    assert edge_count("--since", "2999-12-31") == 0
    assert edge_count("--until", "2000-01-01") == 0
    assert edge_count("--since", "2000-01-01", "--until", "2999-12-31") == 1


def _cli_json(ws: Path, *args: str) -> dict:
    result = CliRunner().invoke(app, ["--root", str(ws), *args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_link_target_state_is_reported_the_same_by_every_interface(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "origin.md": "# Origin\n\nSee [Target](target.md).\n",
        "target.md": "# Target\n\nTarget content.\n",
        "other.md": "# Other\n\nOther content.\n",
    })
    origin, target, other = ids["origin.md"], ids["target.md"], ids["other.md"]

    def views() -> dict[str, list[tuple[str, str]]]:
        """(relationship type, target doc_id) pairs for `origin`, as each read-only interface reports them."""
        return {
            "doc detail": [(r["relation_type"], r["target_doc_id"]) for r in client.get(f"/api/docs/{origin}").json()["relations"]["outgoing"]],
            "expand": [(r["relation_type"], r["target_doc_id"]) for r in _cli_json(ws, "expand", origin, "--direction", "out")["data"]["explicit_relations"]],
            "/api/graph": [(e["type"], e["target"][4:]) for e in _unpack_edges(client.get("/api/graph", params={"scope": "docs"}).json()) if e["source"] == f"doc:{origin}"],
            "knowledge edges": [(e["predicate"], e["target_node_id"][4:]) for e in client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin}", "direction": "out"}).json()["edges"]],
            "kb-cli graph": [(e["predicate"], e["target_node_id"][4:]) for e in _cli_json(ws, "graph", f"doc:{origin}", "--direction", "out")["data"]["edges"]],
        }

    def assert_everywhere(expected: list[tuple[str, str]]) -> None:
        reported = views()
        assert {name: value for name, value in reported.items() if value != expected} == {}
        assert [path["node_ids"][-1][4:] for path in _cli_json(ws, "graph", f"doc:{origin}", "--depth", "2")["data"]["paths"]] == [t for _, t in expected]

    def set_status(doc_id: str, status: str) -> None:
        revision = client.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]
        response = client.put(f"/api/docs/{doc_id}", json={"expected_revision": revision, "status": status})
        assert response.status_code == 200, response.text

    linked = [("references", target)]
    assert_everywhere(linked)

    # Deprecated target: no interface reports the link and no path reaches the target.
    set_status(target, "deprecated")
    assert_everywhere([])
    set_status(target, "draft")
    assert_everywhere(linked)

    # A deleted source file deprecates its document; restoring the file keeps that
    # status until an editor reactivates the document.
    target_file = tmp_path / "source" / "target.md"
    target_file.unlink()
    run_pipeline(ws, source_id="docs")
    assert_everywhere([])
    target_file.write_text("# Target\n\nRestored target content.\n", encoding="utf-8")
    run_pipeline(ws, source_id="docs")
    assert_everywhere([])
    set_status(target, "draft")
    assert_everywhere(linked)

    # Two active documents answer to the path the link points at: the link is ambiguous.
    meta_path = find_doc_dir(ws, other) / "doc.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["source"]["git"] = {"file_path": "target.md"}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run_index(ws, rebuild=True)
    assert_everywhere([])

    # With one of them deprecated the link resolves to the remaining active document everywhere.
    set_status(other, "deprecated")
    assert_everywhere(linked)
    set_status(other, "draft")
    assert_everywhere([])


def test_relationship_origin_is_reported_and_filtered_as_metadata(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nAlpha content.\n",
        "b.md": "# B\n\nBeta content.\n",
        "c.md": "# C\n\nSee [B](b.md).\n",
    })
    a, b = ids["a.md"], ids["b.md"]
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": a, "target_doc_id": b, "predicate": "depends_on", "action": "add", "expected_revision": 1,
    })
    assert added.status_code == 200, added.text

    def edge_count(*options: str) -> int:
        result = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{a}", *options, "--json"])
        assert result.exit_code == 0, result.output
        return len(json.loads(result.output)["data"]["edges"])

    def hit_count(*options: str) -> int:
        result = CliRunner().invoke(app, ["--root", str(ws), "search", "Beta", "--related-to", a, "--related-type", "depends_on", *options, "--json"])
        assert result.exit_code == 0, result.output
        return len(json.loads(result.output)["data"]["hits"])

    # Every interface names a stored relationship `metadata`, so the value the
    # document page displays is the value the filters accept.
    assert [(r["relation_type"], r["origin"]) for r in client.get(f"/api/docs/{a}").json()["relations"]["outgoing"]] == [("depends_on", "metadata")]
    edge = client.get("/api/knowledge/edges", params={"node_id": f"doc:{a}"}).json()["edges"][0]
    assert (edge["origins"], [item["origin"] for item in edge["evidence"]]) == (["metadata"], ["metadata"])
    assert edge_count("--origin", "metadata") == 1
    assert edge_count("--origin", "editorial") == 1
    assert edge_count("--origin", "markdown") == 0
    assert (hit_count("--related-origin", "metadata"), hit_count("--related-origin", "editorial")) == (1, 1)
    for origin in ("metadata", "editorial"):
        edges = client.get("/api/knowledge/edges", params={"node_id": f"doc:{a}", "origin": origin}).json()["edges"]
        assert [item["predicate"] for item in edges] == ["depends_on"]
        paths = client.get("/api/knowledge/paths", params={"start_node_id": f"doc:{a}", "origin": origin}).json()["paths"]
        assert [path["node_ids"][-1] for path in paths] == [f"doc:{b}"]
    # The alias reaches the path query through the CLI as well.
    paths = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{a}", "--depth", "1", "--origin", "editorial", "--json"])
    assert [path["node_ids"][-1] for path in json.loads(paths.output)["data"]["paths"]] == [f"doc:{b}"]

    # Older projections used `editorial` in both indexed columns and JSON blobs.
    # Queries must keep matching them while every response uses `metadata`.
    db_path = ws / "kb" / "index" / "index.sqlite"
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT edge_id, edge_json FROM graph_edges WHERE source_node_id=? AND predicate='depends_on'",
            (f"doc:{a}",),
        ).fetchone()
        assert row is not None
        legacy_edge = json.loads(row[1])
        legacy_edge["origins"] = ["editorial"]
        conn.execute("UPDATE graph_edges SET origins_json=?, edge_json=? WHERE edge_id=?", ('["editorial"]', json.dumps(legacy_edge), row[0]))
        evidence = conn.execute("SELECT evidence_id, evidence_json FROM graph_evidence WHERE edge_id=?", (row[0],)).fetchone()
        legacy_evidence = json.loads(evidence[1])
        legacy_evidence["origin"] = "editorial"
        conn.execute(
            "UPDATE graph_evidence SET origin='editorial', evidence_json=? WHERE evidence_id=?",
            (json.dumps(legacy_evidence), evidence[0]),
        )

    for origin in ("metadata", "editorial"):
        assert edge_count("--origin", origin) == 1
        assert hit_count("--related-origin", origin) == 1
        legacy_edges = client.get("/api/knowledge/edges", params={"node_id": f"doc:{a}", "origin": origin}).json()["edges"]
        assert legacy_edges[0]["origins"] == ["metadata"]
        assert [item["origin"] for item in legacy_edges[0]["evidence"]] == ["metadata"]
        legacy_paths = client.get("/api/knowledge/paths", params={"start_node_id": f"doc:{a}", "origin": origin}).json()["paths"]
        assert legacy_paths[0]["edges"][0]["origins"] == ["metadata"]
    assert client.get(f"/api/docs/{a}").json()["relations"]["outgoing"][0]["origins"] == ["metadata"]
    graph_edge = next(edge for edge in _unpack_edges(client.get("/api/graph", params={"scope": "docs"}).json()) if edge["type"] == "depends_on")
    assert graph_edge["origin"] == "metadata"


def test_rejected_relationship_visibility_is_consistent_across_read_surfaces(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [Beta](b.md).\n",
        "b.md": "# Beta\n\nBeta content.\n",
        "c.md": "# Gamma\n\nGamma content.\n",
    })
    source_id, target_id, added_target_id = ids["a.md"], ids["b.md"], ids["c.md"]
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id,
        "target_doc_id": added_target_id,
        "predicate": "tests",
        "action": "add",
        "expected_revision": _doc_revision(client, source_id),
    })
    assert added.status_code == 200, added.text
    added_edge_id = added.json()["edge_id"]
    body_edge_id = stable_edge_id(source_id, "references", target_id)
    rejected = client.post("/api/knowledge/edges", json={
        "edge_id": body_edge_id,
        "predicate": "references",
        "action": "delete",
        "expected_revision": added.json()["revision"],
        "reason": "Not a real reference",
    })
    assert rejected.status_code == 200, rejected.text

    def cli(*args: str) -> dict:
        result = CliRunner().invoke(app, ["--root", str(ws), *args, "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)["data"]

    expanded = cli("expand", source_id, "--direction", "out")["explicit_relations"]
    detail = client.get(f"/api/docs/{source_id}").json()["relations"]["outgoing"]
    canvas = _unpack_edges(client.get("/api/graph", params={"scope": "docs"}).json())
    graph = cli("graph", f"doc:{source_id}")["edges"]
    active_edge_ids = {added_edge_id}
    assert {row["edge_id"] for row in expanded} == active_edge_ids
    assert {row["edge_id"] for row in detail} == active_edge_ids
    assert {(row["source"], row["type"], row["target"]) for row in canvas} == {
        (f"doc:{source_id}", "tests", f"doc:{added_target_id}")
    }
    assert {row["edge_id"] for row in graph} == active_edge_ids

    expanded_all = cli("expand", source_id, "--direction", "out", "--include-rejected")["explicit_relations"]
    detail_all = client.get(f"/api/docs/{source_id}", params={"include_rejected": "true"}).json()["relations"]["outgoing"]
    assert {row["edge_id"] for row in expanded_all} == {body_edge_id, added_edge_id}
    rejected_detail = next(row for row in detail_all if row["edge_id"] == body_edge_id)
    assert rejected_detail["effective_state"] == "rejected"
    assert rejected_detail["reason"] == "Not a real reference"

    rejected_graph = cli("graph", f"doc:{source_id}", "--effective-state", "rejected")["edges"]
    assert {row["edge_id"] for row in rejected_graph} == {body_edge_id}
    assert {
        (row["source"], row["type"], row["target"])
        for row in _unpack_edges(client.get("/api/graph", params={"scope": "docs"}).json())
    } == {(f"doc:{source_id}", "tests", f"doc:{added_target_id}")}
    untyped = cli("search", "Beta", "--related-to", source_id)["hits"]
    rejected_typed = cli("search", "Beta", "--related-to", source_id, "--related-type", "references")["hits"]
    active_typed = cli("search", "Gamma", "--related-to", source_id, "--related-type", "tests")["hits"]
    assert untyped == []
    assert rejected_typed == []
    assert [row["doc_id"] for row in active_typed] == [added_target_id]


def test_include_deprecated_diagnostic_override(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [B](b.md).\n",
        "b.md": "# B\n\nBeta content.\n",
    })
    a, b = ids["a.md"], ids["b.md"]
    with sqlite3.connect(ws / "kb" / "index" / "index.sqlite") as conn:
        conn.execute("UPDATE docs_meta SET status = 'deprecated' WHERE doc_id = ?", (b,))

    # Default read surfaces exclude edges touching deprecated documents.
    assert _cli_json(ws, "graph", f"doc:{a}")["data"]["edges"] == []
    assert _cli_json(ws, "expand", a)["data"]["explicit_relations"] == []
    assert client.get("/api/knowledge/edges", params={"node_id": f"doc:{a}"}).json()["edges"] == []
    assert client.get("/api/knowledge/paths", params={"start_node_id": f"doc:{a}"}).json()["paths"] == []

    # Diagnostic --include-deprecated / include_deprecated=true reveals them.
    assert len(_cli_json(ws, "graph", f"doc:{a}", "--include-deprecated")["data"]["edges"]) == 1
    assert len(_cli_json(ws, "graph", f"doc:{a}", "--depth", "2", "--include-deprecated")["data"]["paths"]) == 1
    assert len(_cli_json(ws, "expand", a, "--include-deprecated")["data"]["explicit_relations"]) == 1
    assert len(client.get("/api/knowledge/edges", params={"node_id": f"doc:{a}", "include_deprecated": "true"}).json()["edges"]) == 1
    assert len(client.get("/api/knowledge/paths", params={"start_node_id": f"doc:{a}", "include_deprecated": "true"}).json()["paths"]) == 1


def test_knowledge_edges_add_edit_delete_and_error_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kb_cli.core.pipeline.merge_review import merge_doc
    from kb_cli.core.search import index as index_mod
    from kb_cli.core.search.knowledge_graph import stable_edge_id

    runner = CliRunner()
    ws = tmp_path / "ws-edges"
    assert runner.invoke(cli_app, ["init", "--dir", str(ws)]).exit_code == 0
    docs_dir = ws / "kb" / "sources" / "files" / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "a.md").write_text("# Doc A\n\n## 1. Overview\n\nMentions ERR_SHARED_01.\n", encoding="utf-8")
    (docs_dir / "b.md").write_text("# Doc B\n\n## 1. Overview\n\nAlso mentions ERR_SHARED_01.\n", encoding="utf-8")
    (docs_dir / "c.md").write_text("# Doc C\n\n## 1. Overview\n\nStandalone doc.\n", encoding="utf-8")
    (docs_dir / "dep.md").write_text("# Doc Dep\n\n## 1. Overview\n\nWill be deprecated.\n", encoding="utf-8")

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
    assert runner.invoke(cli_app, ["--root", str(ws), "pipeline", "run", "--all"]).exit_code == 0

    client = TestClient(create_app(ws))
    cat = client.get("/api/catalog").json()["docs"]
    by_title = {d["title"]: d["doc_id"] for d in cat}
    doc_a, doc_b, doc_c, doc_dep = by_title["Doc A"], by_title["Doc B"], by_title["Doc C"], by_title["Doc Dep"]
    assert runner.invoke(cli_app, ["--root", str(ws), "review", doc_dep, "--status", "deprecated"]).exit_code == 0
    assert runner.invoke(cli_app, ["--root", str(ws), "index"]).exit_code == 0

    # Legacy actions and legacy routes are removed
    for legacy_act in ("confirm", "withdraw", "reject", "restore"):
        r_leg = client.post("/api/knowledge/edges", json={
            "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "references",
            "expected_revision": 1, "action": legacy_act,
        })
        assert r_leg.status_code == 400
        assert r_leg.json()["detail"]["code"] == "INVALID_ACTION"
    assert client.post(f"/api/docs/{doc_a}/relations", json={
        "target_doc_id": doc_c, "relation_type": "references", "expected_revision": 1,
    }).status_code in (404, 405)

    # 409 DOC_DEPRECATED on add
    r_dep = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_dep, "predicate": "references",
        "expected_revision": 1, "action": "add",
    })
    assert r_dep.status_code == 409
    assert r_dep.json()["detail"]["code"] == "DOC_DEPRECATED"

    # 1. Pure human edge: add, edit (and 409 REVISION_MISMATCH), physical delete with zero tombstone
    r_add = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "depends_on",
        "expected_revision": 1, "action": "add", "note": "initial",
    })
    assert r_add.status_code == 200
    assert r_add.json()["revision"] == 2
    ac_edge_id = r_add.json()["edge_id"]

    r_stale = client.post("/api/knowledge/edges", json={
        "edge_id": ac_edge_id, "predicate": "depends_on", "expected_revision": 1,
        "action": "edit", "note": "stale",
    })
    assert r_stale.status_code == 409
    assert r_stale.json()["detail"]["code"] == "REVISION_MISMATCH"

    r_edit = client.post("/api/knowledge/edges", json={
        "edge_id": ac_edge_id, "predicate": "depends_on", "expected_revision": 2,
        "action": "edit", "note": "updated note",
    })
    assert r_edit.status_code == 200
    assert r_edit.json()["revision"] == 3

    r_del_human = client.post("/api/knowledge/edges", json={
        "edge_id": ac_edge_id, "expected_revision": 3, "action": "delete",
    })
    assert r_del_human.status_code == 200
    assert r_del_human.json()["revision"] == 4
    reviews_path = ws / "kb" / "edge-reviews.json"
    assert not reviews_path.exists() or ac_edge_id not in json.loads(reviews_path.read_text(encoding="utf-8"))
    assert runner.invoke(cli_app, ["--root", str(ws), "index", "--rebuild"]).exit_code == 0
    assert not any(
        e["edge_id"] == ac_edge_id
        for e in client.get("/api/knowledge/edges", params={"node_id": f"doc:{doc_a}"}).json()["edges"]
    )

    # 2. Pure machine edge (doc -> entity): delete preserves document revision
    entity_edges = [
        e for e in client.get("/api/knowledge/edges", params={"node_id": f"doc:{doc_a}"}).json()["edges"]
        if str(e["target_node_id"]).startswith("entity:")
    ]
    assert entity_edges
    ent_edge_id = entity_edges[0]["edge_id"]
    rev_before = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]
    r_del_mach = client.post("/api/knowledge/edges", json={"edge_id": ent_edge_id, "expected_revision": rev_before, "action": "delete"})
    assert r_del_mach.status_code == 200
    assert client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"] == rev_before

    # 3. Mixed edge (metadata + inferred): add -> delete writes exclusion first, retry completes cleanup, re-add clears exclusion
    rev_a = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]
    r_mix_add = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_b, "predicate": "references",
        "expected_revision": rev_a, "action": "add", "note": "mixed",
    })
    assert r_mix_add.status_code == 200
    mix_edge_id = r_mix_add.json()["edge_id"]
    rev_a = r_mix_add.json()["revision"]

    # Simulate interrupted delete: exclusion persisted in edge-reviews.json while relations[] still has the entry
    from kb_cli.core.search.knowledge_graph import save_edge_review
    save_edge_review(ws, mix_edge_id, review_state="rejected", actor={"actor_id": "test"})
    assert runner.invoke(cli_app, ["--root", str(ws), "index"]).exit_code == 0
    r_retry = client.post("/api/knowledge/edges", json={
        "edge_id": mix_edge_id, "source_doc_id": doc_a, "target_doc_id": doc_b,
        "predicate": "references", "expected_revision": rev_a, "action": "delete",
    })
    assert r_retry.status_code == 200
    assert r_retry.json()["revision"] == rev_a + 1
    rev_a = r_retry.json()["revision"]
    # Second retry is idempotent 200
    r_idem = client.post("/api/knowledge/edges", json={
        "edge_id": mix_edge_id, "source_doc_id": doc_a, "target_doc_id": doc_b,
        "predicate": "references", "expected_revision": rev_a, "action": "delete",
    })
    assert r_idem.status_code == 200

    # Re-add clears prior exclusion on the mixed edge
    r_readd = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_b, "predicate": "references",
        "expected_revision": rev_a, "action": "add", "note": "restored",
    })
    assert r_readd.status_code == 200
    rev_a = r_readd.json()["revision"]
    assert mix_edge_id not in json.loads(reviews_path.read_text(encoding="utf-8"))

    # 4. 404 EDGE_NOT_FOUND for unknown edge_id
    r_404 = client.post("/api/knowledge/edges", json={
        "edge_id": "edge_does_not_exist", "action": "delete",
    })
    assert r_404.status_code == 404
    assert r_404.json()["detail"]["code"] == "EDGE_NOT_FOUND"

    # 5. Simulated post-write index refresh failure -> 503 GRAPH_PROJECTION_PENDING -> kb-cli index recovery
    with monkeypatch.context() as mp:
        mp.setattr(index_mod, "run_index", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
        r_pend = client.post("/api/knowledge/edges", json={
            "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "references",
            "expected_revision": rev_a, "action": "add",
        })
        assert r_pend.status_code == 503
        assert r_pend.json()["detail"]["code"] == "GRAPH_PROJECTION_PENDING"
    assert runner.invoke(cli_app, ["--root", str(ws), "index"]).exit_code == 0
    rev_a = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]

    # 6. Post-staging relation edits survive merge --accept-proposed (Task 4.3)
    put_edit = client.put(f"/api/docs/{doc_a}", json={"expected_revision": rev_a, "content": "# Doc A\n\n## 1. Overview\n\nHuman edit before upstream v2.\n"})
    assert put_edit.status_code == 200
    (docs_dir / "a.md").write_text("# Doc A\n\n## 1. Overview\n\nUpstream v2.\n", encoding="utf-8")
    runner.invoke(cli_app, ["--root", str(ws), "pipeline", "run", "--all"])
    rev_locked = client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"]
    r_post_stage = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_c, "predicate": "implements",
        "expected_revision": rev_locked, "action": "add", "note": "post-stage",
    })
    assert r_post_stage.status_code == 200
    merge_doc(ws, doc_id=doc_a, accept_proposed=True)
    merged_rels = client.get(f"/api/docs/{doc_a}").json()["meta"]["relations"]
    assert any(r["type"] == "implements" and r["target_doc_id"] == doc_c for r in merged_rels)

    # 7. EDGE_REVIEWS_CORRUPT blocks mutations
    reviews_path.write_text("{corrupt json", encoding="utf-8")
    r_corrupt = client.post("/api/knowledge/edges", json={
        "edge_id": stable_edge_id(doc_a, "implements", doc_c),
        "expected_revision": client.get(f"/api/docs/{doc_a}").json()["meta"]["governance"]["revision"],
        "action": "delete",
    })
    assert r_corrupt.status_code == 409
    assert r_corrupt.json()["detail"]["code"] == "EDGE_REVIEWS_CORRUPT"


def test_api_graph_unified_format_and_on_demand_detail(tmp_path: Path) -> None:
    ws = tmp_path / "compact-ws"
    init_workspace(ws)
    source = tmp_path / "compact-src"
    source.mkdir()
    (source / "a.md").write_text("# A\n\nSee [B](b.md).\n", encoding="utf-8")
    (source / "b.md").write_text("# B\n\nTarget doc.\n", encoding="utf-8")
    add_source(ws, source_id="docs", source_type="local_dir", path=str(source), category="product_doc", scenario="requirement_spec")
    run_pipeline(ws, source_id="docs")

    client = _client(ws, tmp_path)
    resp = client.get("/api/graph", params={"scope": "all"}, headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    data = resp.json()
    assert "edges_compact" not in data
    assert len(data["edges"]) == 1
    row0 = data["edges"][0]
    assert len(row0) == 5
    nodes = data["nodes"]
    assert "summary" not in nodes[0]["meta"]
    assert "tags" not in nodes[0]["meta"]
    assert data["edge_types"][row0[2]] == "references"

    detail = client.get("/api/knowledge/edges", params={"node_id": nodes[0]["id"]}).json()
    assert detail["node_detail"] is not None
    assert "summary" in detail["node_detail"]
    assert isinstance(detail["node_detail"]["tags"], list)


def test_code_files_project_imports_extends_calls_doc_edges(tmp_path: Path) -> None:
    ws = tmp_path / "code-doc-edges-ws"
    init_workspace(ws)
    src = tmp_path / "polyglot-src"
    (src / "pypkg").mkdir(parents=True)
    (src / "pypkg" / "base.py").write_text(
        "class PyBase:\n    pass\n\ndef py_helper():\n    return 1\n",
        encoding="utf-8",
    )
    (src / "pypkg" / "child.py").write_text(
        "from pypkg.base import PyBase, py_helper\n\n"
        "class PyChild(PyBase):\n"
        "    def run(self):\n"
        "        return py_helper()\n",
        encoding="utf-8",
    )
    (src / "javapkg").mkdir(parents=True)
    (src / "javapkg" / "BaseService.java").write_text(
        "package javapkg;\n"
        "public class BaseService {\n"
        "    public static void ping() {}\n"
        "}\n",
        encoding="utf-8",
    )
    (src / "javapkg" / "ChildService.java").write_text(
        "package javapkg;\n"
        "import javapkg.BaseService;\n"
        "public class ChildService extends BaseService {\n"
        "    public void run() {\n"
        "        BaseService.ping();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (src / "jspkg").mkdir(parents=True)
    (src / "jspkg" / "base.ts").write_text(
        "export class TsBase {}\nexport function tsHelper() { return 1; }\n",
        encoding="utf-8",
    )
    (src / "jspkg" / "child.ts").write_text(
        "import { TsBase, tsHelper } from './base';\n"
        "export class TsChild extends TsBase {\n"
        "  run() {\n"
        "    return tsHelper();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    add_source(ws, source_id="py", source_type="local_dir", path=str(src), category="code", scenario="python", glob="pypkg/*.py")
    add_source(ws, source_id="java", source_type="local_dir", path=str(src), category="code", scenario="java", glob="javapkg/*.java")
    add_source(ws, source_id="ts", source_type="local_dir", path=str(src), category="code", scenario="js_ts", glob="jspkg/*.ts")
    run_pipeline(ws, source_id="py")
    run_pipeline(ws, source_id="java")
    run_pipeline(ws, source_id="ts")

    py_base = f"doc:{make_doc_id(normalize_source_key('py', 'pypkg/base.py', 'local_dir'))}"
    py_child = f"doc:{make_doc_id(normalize_source_key('py', 'pypkg/child.py', 'local_dir'))}"
    java_base = f"doc:{make_doc_id(normalize_source_key('java', 'javapkg/BaseService.java', 'local_dir'))}"
    java_child = f"doc:{make_doc_id(normalize_source_key('java', 'javapkg/ChildService.java', 'local_dir'))}"
    ts_base = f"doc:{make_doc_id(normalize_source_key('ts', 'jspkg/base.ts', 'local_dir'))}"
    ts_child = f"doc:{make_doc_id(normalize_source_key('ts', 'jspkg/child.ts', 'local_dir'))}"

    client = _client(ws, tmp_path)
    payload = client.get("/api/graph", params={"scope": "docs"}).json()
    edges = {(e["source"], e["type"], e["target"], e["origin"]) for e in _unpack_edges(payload)}

    for src_doc, dst_doc in ((py_child, py_base), (java_child, java_base), (ts_child, ts_base)):
        assert (src_doc, "imports", dst_doc, "ast") in edges
        assert (src_doc, "extends", dst_doc, "ast") in edges
        assert (src_doc, "calls", dst_doc, "ast") in edges


def test_graph_api_limit_zero_returns_all_nodes(tmp_path: Path) -> None:
    ws = tmp_path / "ws_all_nodes"
    init_workspace(ws)
    src = tmp_path / "docs_src"
    src.mkdir()
    for i in range(25):
        (src / f"doc_{i:02d}.md").write_text(f"# Doc {i}\n\nBody {i}\n", encoding="utf-8")

    add_source(ws, source_id="docs", source_type="local_dir", path=str(src), category="product_doc", scenario="requirement_spec", glob="*.md")
    run_pipeline(ws, source_id="docs")

    client = _client(ws, tmp_path)
    capped = client.get("/api/graph", params={"scope": "docs", "limit": 20}).json()
    assert capped["limit"] == 20
    assert capped["truncated"] is True
    assert len(capped["nodes"]) == 20

    unlimited = client.get("/api/graph", params={"scope": "docs", "limit": 0}).json()
    assert unlimited["limit"] == 0
    assert unlimited["truncated"] is False
    assert len(unlimited["nodes"]) == 25
    assert unlimited["stats"]["total_nodes"] == 25



