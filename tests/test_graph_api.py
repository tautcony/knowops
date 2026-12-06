"""Tests for the relationship / CodeGraph visualization API."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.config import init_workspace
from kb_cli.core.db import ensure_index_schema, migrate_index_db_in_tx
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
    relation = {"relation_type": "references", "status": "draft", "resolution": "resolved", "origin": "markdown", "readonly": True, "note": None}
    outgoing = origin["relations"]["outgoing"]
    incoming = target["relations"]["incoming"]
    assert len(outgoing) == len(incoming) == 1
    assert outgoing[0]["target_doc_id"] == target_id
    assert {key: outgoing[0][key] for key in relation} == relation
    assert {key: incoming[0][key] for key in relation} == relation
    assert incoming[0]["edge_id"] == outgoing[0]["edge_id"]
    assert outgoing[0]["review_state"] == incoming[0]["review_state"] == "draft"
    assert outgoing[0]["effective_state"] == incoming[0]["effective_state"] == "active"

    graph = client.get("/api/graph", params={"scope": "docs"}).json()
    assert len(graph["edges"]) == 1
    edge = graph["edges"][0]
    assert (edge["source"], edge["target"], edge["type"]) == (f"doc:{origin_id}", f"doc:{target_id}", "references")
    assert (edge["status"], edge["origin"], edge["readonly"]) == ("draft", "markdown", True)
    result = CliRunner().invoke(app, ["--root", str(ws), "expand", target_id, "--direction", "in", "--json"])
    assert result.exit_code == 0, result.output
    expanded = json.loads(result.output)["data"]["explicit_relations"]
    assert [(row["target_doc_id"], row["direction"], row["relation_status"], row["relation_origin"]) for row in expanded] == [
        (origin_id, "in", "resolved", "markdown")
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
        assert [(edge["status"], edge["resolution"], edge["origin"], edge["readonly"]) for edge in outgoing()] == [
            ("draft", "resolved", "markdown", True)
        ]

    assert outgoing() == []
    target_file.write_text("# Target\n\nInstallation guide for the project.\n", encoding="utf-8")
    sync_sources(ws, source_id="docs")
    process_sync_chunk(ws, source_id="docs", source_keys=[target_key])
    assert run_index(ws, doc_id=target_id)["indexed_docs"] == 1
    assert_body_edge()

    relation_api = f"/api/docs/{origin_id}/relations"
    source_revision = client.get(f"/api/docs/{origin_id}").json()["meta"]["governance"]["revision"]
    manual = client.post(relation_api, json={"target_doc_id": target_id, "relation_type": "references", "note": "manual", "expected_revision": source_revision})
    assert manual.status_code == 200, manual.text
    manual_edges = outgoing()
    assert [{key: manual_edges[0][key] for key in ("target_doc_id", "relation_type", "status", "origin", "readonly", "note")} ] == [{
        "target_doc_id": target_id, "relation_type": "references", "status": "draft",
        "origin": "metadata", "readonly": False, "note": "manual",
    }]
    removed = client.delete(relation_api, params={"target_doc_id": target_id, "relation_type": "references", "expected_revision": manual.json()["revision"]})
    assert removed.status_code == 200, removed.text
    assert_body_edge()
    graph_edges = client.get("/api/graph", params={"scope": "docs"}).json()["edges"]
    assert [(edge["origin"], edge["readonly"]) for edge in graph_edges] == [("markdown", True)]
    repeated = client.delete(relation_api, params={"target_doc_id": target_id, "relation_type": "references", "expected_revision": removed.json()["revision"]})
    assert repeated.json()["revision"] == removed.json()["revision"]
    assert_body_edge()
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
    assert edge["review_state"] == "draft"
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

    withdrawn = client.post("/api/knowledge/edges", json={
        "source_doc_id": origin_id, "target_doc_id": target_id, "predicate": "references",
        "action": "withdraw", "reason": "Editorial support withdrawn",
        "expected_revision": edited.json()["revision"],
    })
    assert withdrawn.status_code == 200, withdrawn.text
    third = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"}).json()
    assert [item["origin"] for item in third["edges"][0]["evidence"]] == ["markdown", "markdown"]

    (ws / "kb" / "index" / "index.sqlite").unlink()
    run_index(ws, rebuild=True)
    rebuilt = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"}).json()
    assert rebuilt["edges"][0]["edge_id"] == edge["edge_id"]
    assert len(rebuilt["edges"][0]["evidence"]) == 2


def test_drafts_are_traversable_and_review_is_a_separate_transition(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references",
        "action": "add", "note": "Draft relationship", "reason": "Initial proposal",
        "expected_revision": _doc_revision(client, source_id),
    })
    assert added.status_code == 200, added.text
    confirmed = client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()
    assert len(confirmed["edges"]) == 1
    assert confirmed["edges"][0]["effective_state"] == "active"
    assert confirmed["edges"][0]["review_state"] == "draft"

    rejected = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references",
        "action": "reject", "reason": "Evidence does not support this link",
        "expected_revision": added.json()["revision"],
    })
    assert rejected.status_code == 200, rejected.text
    assert client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"] == []
    source_meta = client.get(f"/api/docs/{source_id}").json()["meta"]
    assert all(item["status"] in {"confirmed", "draft"} for item in source_meta.get("relations", []))
    validation = CliRunner().invoke(app, ["--root", str(ws), "validate", "--strict", "--json"])
    assert validation.exit_code == 0, validation.output
    rejected_edges = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "direction": "out", "effective_state": "rejected",
    }).json()["edges"]
    assert rejected_edges[0]["effective_state"] == "rejected"

    confirmed_again = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references",
        "action": "confirm", "reason": "Rechecked source material",
        "expected_revision": rejected.json()["revision"],
    })
    assert confirmed_again.status_code == 200, confirmed_again.text
    active = client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"]
    assert active[0]["effective_state"] == "active"
    assert active[0]["review_state"] == "confirmed"


def test_pending_relation_notes_and_rebuild(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    relation_schema = client.get("/openapi.json").json()["components"]["schemas"]["DocRelationRequest"]
    assert "status" not in relation_schema["properties"]
    assert "expected_revision" in relation_schema["required"]
    relation_url = f"/api/docs/{source_id}/relations"
    before_revision = client.get(f"/api/docs/{source_id}").json()["meta"]["governance"]["revision"]
    created = client.post(relation_url, json={
        "target_doc_id": target_id, "relation_type": "depends_on", "status": "draft",
        "note": "Initial pending note", "reason": "Needs review", "expected_revision": before_revision,
    })
    assert created.status_code == 200, created.text
    first_pending = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "direction": "out", "effective_state": "any",
    }).json()
    pending_edge = next(edge for edge in first_pending["edges"] if edge["predicate"] == "depends_on")
    assert pending_edge["effective_state"] == "active"
    assert pending_edge["review_state"] == "draft"

    updated = client.post(relation_url, json={
        "target_doc_id": target_id, "relation_type": "depends_on", "status": "draft",
        "note": "Updated pending note", "reason": "Clarify review request", "expected_revision": created.json()["revision"],
    })
    assert updated.status_code == 200, updated.text
    current = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "direction": "out", "effective_state": "any",
    }).json()
    current_edge = next(edge for edge in current["edges"] if edge["predicate"] == "depends_on")
    assert current_edge["evidence"][0]["note"] == "Updated pending note"

    run_index(ws, rebuild=True)
    rebuilt = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "direction": "out", "effective_state": "any",
    }).json()
    assert next(edge for edge in rebuilt["edges"] if edge["predicate"] == "depends_on")["evidence"][0]["note"] == "Updated pending note"


def test_workspace_switch_gates_only_explicit_review_and_legacy_create_stays_draft(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    config_path = ws / "kb-cli.yaml"
    config_path.write_text(config_path.read_text(encoding="utf-8").replace("allow_draft_unlock: true", "allow_draft_unlock: false"), encoding="utf-8")
    client = _client(ws, tmp_path)
    for action in ("confirm", "reject"):
        missing = client.post("/api/knowledge/edges", json={
            "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on",
            "expected_revision": 0, "action": action,
        })
        assert missing.status_code == 404

    doc = client.get(f"/api/docs/{source_id}").json()
    legacy_create = client.post(f"/api/docs/{source_id}/relations", json={
        "target_doc_id": target_id, "relation_type": "depends_on", "status": "confirmed",
        "expected_revision": doc["meta"]["governance"]["revision"],
    })
    assert legacy_create.status_code == 200, legacy_create.text
    relation = next(item for item in legacy_create.json()["relations"] if item["target_doc_id"] == target_id)
    assert relation["status"] == "draft"
    edge = next(item for item in client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"] if item["predicate"] == "depends_on")
    assert edge["effective_state"] == "active"
    assert edge["review_state"] == "draft"
    assert client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on",
        "action": "confirm", "expected_revision": legacy_create.json()["revision"],
    }).status_code == 409

    config_path.write_text(config_path.read_text(encoding="utf-8").replace("allow_draft_unlock: false", "allow_draft_unlock: true"), encoding="utf-8")
    reviewed = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on",
        "action": "confirm", "expected_revision": _doc_revision(client, source_id),
    })
    assert reviewed.status_code == 200, reviewed.text
    reviewed_edge = next(item for item in client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"] if item["predicate"] == "depends_on")
    assert reviewed_edge["effective_state"] == "active"
    assert reviewed_edge["review_state"] == "confirmed"

    config_path.write_text(config_path.read_text(encoding="utf-8").replace("allow_draft_unlock: true", "allow_draft_unlock: false"), encoding="utf-8")
    assert next(item for item in client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"] if item["predicate"] == "depends_on")["effective_state"] == "active"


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
    assert entity_edge["review_state"] == "draft"
    review = client.post("/api/knowledge/edges", json={
        "edge_id": entity_edge["edge_id"], "predicate": "mentions",
        "action": "confirm", "expected_revision": _doc_revision(client, source_id),
    })
    assert review.status_code == 200, review.text
    reviewed_entity = client.get("/api/knowledge/edges", params={
        "node_id": f"doc:{source_id}", "direction": "out", "review_state": "confirmed",
    }).json()["edges"]
    assert any(edge["edge_id"] == entity_edge["edge_id"] for edge in reviewed_entity)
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
    assert edge["review_state"] == "draft"
    review = client.post("/api/knowledge/edges", json={
        "edge_id": edge["edge_id"], "predicate": "declares",
        "action": "confirm", "expected_revision": _doc_revision(client, code_doc),
    })
    assert review.status_code == 200, review.text
    reviewed = client.get("/api/knowledge/edges", params={
        "node_id": edge["source_node_id"], "direction": "out", "predicate": "declares", "review_state": "confirmed",
    }).json()["edges"]
    assert any(item["edge_id"] == edge["edge_id"] for item in reviewed)

    rejected = client.post("/api/knowledge/edges", json={
        "edge_id": edge["edge_id"], "predicate": "declares", "action": "reject",
        "expected_revision": _doc_revision(client, code_doc), "reason": "Not a useful declaration",
    })
    assert rejected.status_code == 200, rejected.text
    graph = client.get("/api/graph", params={"scope": "all"}).json()
    assert f"doc:{code_doc}" in {node["id"] for node in graph["nodes"]}
    assert edge["target_node_id"] in {node["id"] for node in graph["nodes"]}
    assert edge["edge_id"] not in {item.get("edge_id") for item in graph["edges"]}


def test_doc_detail_filters_rejected_codegraph_import_supports(tmp_path: Path) -> None:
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
        response = client.post("/api/knowledge/edges", json={"edge_id": edge_id, "predicate": "imports", "action": "reject", "reason": reason})
        assert response.status_code == 200, response.text

    reject(support_ids[0], "First Java import rejected")
    partially_rejected = client.get(f"/api/docs/{origin_id}").json()["relations"]["outgoing"]
    aggregate = next(row for row in partially_rejected if row["target_doc_id"] == target_id and row["relation_type"] == "imports")
    assert aggregate["effective_state"] == "active"
    assert set(aggregate["edge_ids"]) == set(support_ids)

    reject(support_ids[1], "Second Java import rejected")
    default_relations = client.get(f"/api/docs/{origin_id}").json()["relations"]["outgoing"]
    assert not any(row.get("target_doc_id") == target_id and row.get("relation_type") == "imports" for row in default_relations)
    explicit_relations = client.get(f"/api/docs/{origin_id}", params={"include_rejected": "true"}).json()["relations"]["outgoing"]
    rejected_aggregate = next(row for row in explicit_relations if row.get("target_doc_id") == target_id and row.get("relation_type") == "imports")
    assert rejected_aggregate["effective_state"] == "rejected"
    assert rejected_aggregate["review_state"] == "rejected"
    assert rejected_aggregate["reason"] == "First Java import rejected; Second Java import rejected"


def test_index_migrates_legacy_relation_status_to_origin(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            """
            CREATE TABLE doc_relations (
                source_doc_id TEXT NOT NULL,
                relation_type TEXT NOT NULL,
                target_doc_id TEXT NOT NULL,
                note TEXT,
                status TEXT NOT NULL DEFAULT 'confirmed',
                PRIMARY KEY (source_doc_id, relation_type, target_doc_id)
            )
            """
        )
        ensure_index_schema(conn, tmp_path)
        conn.executemany(
            """
            INSERT INTO doc_relations (source_doc_id, relation_type, target_doc_id, status)
            VALUES ('source', 'references', ?, ?)
            """,
            [("body-link", "linked"), ("draft-target", "draft")],
        )
        with conn:
            migrate_index_db_in_tx(conn, tmp_path)
            migrate_index_db_in_tx(conn, tmp_path)
        assert conn.execute(
            "SELECT target_doc_id, status, origin FROM doc_relations ORDER BY target_doc_id"
        ).fetchall() == [
            ("body-link", "resolved", "markdown"),
            ("draft-target", "draft", "metadata"),
        ]
    finally:
        conn.close()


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
        f"/api/docs/{source_id}/relations",
        json={"target_doc_id": target_id, "relation_type": "references", "note": "manual", "expected_revision": client.get(f"/api/docs/{source_id}").json()["meta"]["governance"]["revision"]},
    )
    assert created.status_code == 200

    payload = client.get("/api/graph", params={"scope": "docs"}).json()

    assert payload["index_ready"] is True
    assert {node["id"] for node in payload["nodes"]} == {f"doc:{source_id}", f"doc:{target_id}"}
    assert len(payload["edges"]) == 1
    edge = payload["edges"][0]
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
        f"/api/docs/{doc_ids[0]}/relations",
        json={"target_doc_id": doc_ids[1], "relation_type": "references", "expected_revision": client.get(f"/api/docs/{doc_ids[0]}").json()["meta"]["governance"]["revision"]},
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
    assert len(payload["edges"]) >= 1
    assert all(edge["status"] == "draft" for edge in payload["edges"])
    assert all(edge["origin"] == "metadata" and not edge["readonly"] for edge in payload["edges"])

    # Confirm A -> B using the revision of the pending projected edge.
    pending = client.get("/api/knowledge/edges", params={"node_id": f"doc:{doc_a}", "direction": "out", "effective_state": "any"}).json()
    draft_edge = next(edge for edge in pending["edges"] if edge["target_node_id"] == f"doc:{doc_b}")
    assert draft_edge["effective_state"] == "active"
    assert draft_edge["review_state"] == "draft"
    confirm_resp = client.post("/api/knowledge/edges", json={
        "source_doc_id": doc_a, "target_doc_id": doc_b, "predicate": "references",
        "action": "confirm", "reason": "Reviewed shared entity suggestion",
        "expected_revision": _doc_revision(client, doc_a),
    })
    assert confirm_resp.status_code == 200

    # Delete B -> A and verify it stays deleted (not resurrected by single-doc index)
    del_resp = client.delete(
        f"/api/docs/{doc_b}/relations",
        params={"target_doc_id": doc_a, "relation_type": "references", "expected_revision": client.get(f"/api/docs/{doc_b}").json()["meta"]["governance"]["revision"]},
    )
    assert del_resp.status_code == 200
    after = client.get("/api/graph", params={"scope": "docs"}).json()
    assert len(after["edges"]) == 1
    assert after["edges"][0]["source"] == f"doc:{doc_a}"
    assert after["edges"][0]["status"] == "confirmed"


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
    assert len(payload["edges"]) == 1
    assert payload["edges"][0]["type"] == "depends_on"
    assert payload["edges"][0]["status"] == "draft"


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


def test_legacy_graph_projection_pending_upgrade_and_mutation_recovery(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nAlpha content.\n",
        "b.md": "# B\n\nBeta content.\n",
    })
    a, b = ids["a.md"], ids["b.md"]
    a_meta_path = find_doc_dir(ws, a) / "doc.meta.json"
    a_meta = json.loads(a_meta_path.read_text(encoding="utf-8"))
    a_meta["relations"] = [
        {"type": "depends_on", "target_doc_id": b, "status": "confirmed", "note": "confirmed before upgrade"},
        {"type": "references", "target_doc_id": b, "status": "draft", "note": "draft before upgrade"},
    ]
    a_meta_path.write_text(json.dumps(a_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    run_index(ws, doc_id=a)
    confirmed_id = stable_edge_id(a, "depends_on", b)
    draft_id = stable_edge_id(a, "references", b)
    save_edge_review(
        ws,
        confirmed_id,
        review_state="confirmed",
        actor={"actor_id": "reviewer-a", "actor_kind": "test"},
        reason="verified",
    )

    # Recreate the old index shape: relationships remain, the graph projection does not.
    db_path = ws / "kb" / "index" / "index.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE graph_evidence")
        conn.execute("DROP TABLE graph_edges")
        conn.execute("DROP TABLE graph_nodes")
        conn.execute("DELETE FROM index_meta WHERE key='graph_projection_state'")
        conn.execute("ALTER TABLE doc_relations DROP COLUMN origin")

    canonical_reviews = ws / "kb" / "edge-reviews.json"
    legacy_reviews = ws / ".kb-cli" / "edge-reviews.json"
    legacy_reviews.parent.mkdir(parents=True, exist_ok=True)
    canonical_reviews.replace(legacy_reviews)

    # Opening document details takes an exclusive lock only to migrate the old schema.
    detail = client.get(f"/api/docs/{a}")
    assert detail.status_code == 200, detail.text
    outgoing = detail.json()["relations"]["outgoing"]
    incoming = client.get(f"/api/docs/{b}").json()["relations"]["incoming"]
    by_type = {row["relation_type"]: row for row in outgoing}
    assert by_type["depends_on"]["status"] == "confirmed"
    assert by_type["depends_on"]["edge_id"] == confirmed_id
    assert by_type["depends_on"]["actor"]["actor_id"] == "reviewer-a"
    assert by_type["references"]["status"] == "draft"
    assert by_type["references"]["edge_id"] == draft_id
    assert {row["edge_id"] for row in incoming} == {confirmed_id, draft_id}
    assert legacy_reviews.is_file() and not canonical_reviews.exists()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT value FROM index_meta WHERE key='graph_projection_state'").fetchone() == ("pending",)
        # Older releases could already have empty graph tables without the marker.
        conn.execute("DELETE FROM index_meta WHERE key='graph_projection_state'")

    expanded = CliRunner().invoke(app, ["--root", str(ws), "expand", a, "--direction", "out", "--json"])
    assert expanded.exit_code == 0, expanded.output
    assert {(row["relation_type"], row["relation_status"]) for row in json.loads(expanded.output)["data"]["explicit_relations"]} == {
        ("depends_on", "confirmed"), ("references", "draft")
    }
    graph_payload = client.get("/api/graph", params={"scope": "docs"})
    assert graph_payload.status_code == 200, graph_payload.text
    graph_edges = {row["type"]: row for row in graph_payload.json()["edges"]}
    assert graph_edges["depends_on"]["edge_id"] == confirmed_id
    assert graph_edges["depends_on"]["status"] == "confirmed"
    assert graph_edges["references"]["edge_id"] == draft_id
    assert legacy_reviews.is_file() and not canonical_reviews.exists()

    cli_graph = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{a}", "--json"])
    assert cli_graph.exit_code == 1
    assert json.loads(cli_graph.output)["errors"][0]["code"] == "GRAPH_PROJECTION_PENDING"
    for path, params in (
        ("/api/knowledge/edges", {"node_id": f"doc:{a}"}),
        ("/api/knowledge/paths", {"start_node_id": f"doc:{a}"}),
    ):
        response = client.get(path, params=params)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "GRAPH_PROJECTION_PENDING"
        assert "kb-cli index" in response.json()["detail"]["message"]

    revision = detail.json()["meta"]["governance"]["revision"]
    withdrawn = client.post("/api/knowledge/edges", json={
        "edge_id": confirmed_id, "predicate": "depends_on", "action": "withdraw", "expected_revision": revision,
    })
    assert withdrawn.status_code == 200, withdrawn.text
    assert canonical_reviews.is_file() and not legacy_reviews.exists()
    after = client.get(f"/api/docs/{a}").json()["relations"]["outgoing"]
    assert {row["relation_type"] for row in after} == {"references"}
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT value FROM index_meta WHERE key='graph_projection_state'").fetchone() == ("ready",)
    ready_graph = CliRunner().invoke(app, ["--root", str(ws), "graph", f"doc:{a}", "--json"])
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
            (source, target): rowid
            for rowid, source, target in conn.execute(
                "SELECT rowid, source_doc_id, target_doc_id FROM doc_relations WHERE origin = 'markdown'"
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
    assert indexed_hash != indexed_before[1]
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
    # The surviving edge kept its row: it was neither deleted nor re-inserted.
    assert after[(e, f)] == edges[(e, f)]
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
    stored = [{"type": "depends_on", "target_doc_id": target_id, "status": "draft", "note": "from tab 2"}]
    meta = client.get(f"/api/docs/{source_id}").json()["meta"]
    assert meta["relations"] == stored
    assert meta["governance"]["revision"] == revision + 1

    # Review decisions are versioned by the source document as well.
    for action in ("confirm", "reject"):
        review = client.post("/api/knowledge/edges", json={**edge, "action": action, "reason": "stale", "expected_revision": revision})
        assert review.status_code == 409
        assert review.json()["detail"]["code"] == "REVISION_MISMATCH"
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

    reviewed = client.post("/api/knowledge/edges", json={"edge_id": calls[0]["edge_id"], "predicate": "calls", "action": "confirm"})

    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["revision"] is None
    confirmed = client.get("/api/knowledge/edges", params={"predicate": "calls", "review_state": "confirmed"}).json()["edges"]
    assert [edge["edge_id"] for edge in confirmed] == [calls[0]["edge_id"]]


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
        "action": "confirm", "expected_revision": lagging["edges"][0]["source_revision"],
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
        "a.md": "# A\n\nAlpha content.\n",
        "b.md": "# B\n\nBeta content.\n",
    })
    source_id, target_id = ids["a.md"], ids["b.md"]
    added = client_a.post("/api/knowledge/edges", json={
        "source_doc_id": source_id,
        "target_doc_id": target_id,
        "predicate": "depends_on",
        "action": "add",
        "expected_revision": _doc_revision(client_a, source_id),
    })
    assert added.status_code == 200, added.text
    edge_id = added.json()["edge_id"]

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
        "predicate": "depends_on",
        "action": "reject",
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
    assert edge["review_state"] == "rejected"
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

    for action in ("confirm", "reject"):
        response = client.post("/api/knowledge/edges", json={**edge, "action": action, "reason": "late decision", "expected_revision": revision})

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "EDGE_REVIEWS_CORRUPT"
        assert response.json()["detail"]["path"] == str(reviews)
        assert reviews.read_bytes() == b'{"edge_'
        assert json.loads(legacy.read_text(encoding="utf-8")) == {"edge_legacy": {"review_state": "confirmed"}}
    # A copy is kept for manual repair, and the metadata write was not left half-applied.
    assert (ws / ".kb-cli" / "edge-reviews.corrupt.json").read_bytes() == b'{"edge_'
    assert _doc_revision(client, source_id) == revision
    # A stale revision must not hide the blocker that needs manual repair.
    stale = client.post("/api/knowledge/edges", json={**edge, "action": "confirm", "expected_revision": revision - 1})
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
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
    edge = {"source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on"}
    for action in ("add", "reject"):
        response = client.post("/api/knowledge/edges", json={**edge, "action": action, "expected_revision": _doc_revision(client, source_id)})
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
    (["--review-state", "nope"], "INVALID_REVIEW_STATE"),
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
        ({"review_state": "nope"}, "INVALID_REVIEW_STATE"),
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
            "/api/graph": [(e["type"], e["target"][4:]) for e in client.get("/api/graph", params={"scope": "docs"}).json()["edges"] if e["source"] == f"doc:{origin}"],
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
    graph_edge = next(edge for edge in client.get("/api/graph", params={"scope": "docs"}).json()["edges"] if edge["type"] == "depends_on")
    assert graph_edge["origins"] == ["metadata"]


def test_rejected_relationship_visibility_is_consistent_across_read_surfaces(tmp_path: Path) -> None:
    ws, client, ids = _linked_workspace(tmp_path, {
        "a.md": "# A\n\nSee [Beta](b.md).\n",
        "b.md": "# Beta\n\nBeta content.\n",
        "c.md": "# Gamma\n\nGamma content.\n",
    })
    source_id, target_id, confirmed_target_id = ids["a.md"], ids["b.md"], ids["c.md"]
    confirmed = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id,
        "target_doc_id": confirmed_target_id,
        "predicate": "tests",
        "action": "add",
        "expected_revision": _doc_revision(client, source_id),
    })
    assert confirmed.status_code == 200, confirmed.text
    confirmed = client.post("/api/knowledge/edges", json={
        "edge_id": confirmed.json()["edge_id"],
        "predicate": "tests",
        "action": "confirm",
        "expected_revision": confirmed.json()["revision"],
    })
    assert confirmed.status_code == 200, confirmed.text
    confirmed_edge_id = confirmed.json()["edge_id"]
    added = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id,
        "target_doc_id": target_id,
        "predicate": "depends_on",
        "action": "add",
        "expected_revision": _doc_revision(client, source_id),
    })
    assert added.status_code == 200, added.text
    rejected = client.post("/api/knowledge/edges", json={
        "edge_id": added.json()["edge_id"],
        "predicate": "depends_on",
        "action": "reject",
        "expected_revision": added.json()["revision"],
        "reason": "Not a dependency",
    })
    assert rejected.status_code == 200, rejected.text
    rejected_edge_id = added.json()["edge_id"]
    body_edge_id = stable_edge_id(source_id, "references", target_id)

    def cli(*args: str) -> dict:
        result = CliRunner().invoke(app, ["--root", str(ws), *args, "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)["data"]

    expanded = cli("expand", source_id, "--direction", "out")["explicit_relations"]
    detail = client.get(f"/api/docs/{source_id}").json()["relations"]["outgoing"]
    canvas = client.get("/api/graph", params={"scope": "docs"}).json()["edges"]
    graph = cli("graph", f"doc:{source_id}")["edges"]
    # The same confirmed metadata edge and active body link are visible in all four views.
    active_edge_ids = {body_edge_id, confirmed_edge_id}
    assert {row["edge_id"] for row in expanded} == active_edge_ids
    assert {row["edge_id"] for row in detail} == active_edge_ids
    assert {row["edge_id"] for row in canvas} == active_edge_ids
    assert {row["edge_id"] for row in graph} == active_edge_ids

    # Rejected relations are available only where a caller explicitly asks for them.
    expanded_all = cli("expand", source_id, "--direction", "out", "--include-rejected")["explicit_relations"]
    detail_all = client.get(f"/api/docs/{source_id}", params={"include_rejected": "true"}).json()["relations"]["outgoing"]
    assert {row["edge_id"] for row in expanded_all} == {body_edge_id, confirmed_edge_id, rejected_edge_id}
    rejected_detail = next(row for row in detail_all if row["edge_id"] == rejected_edge_id)
    assert rejected_detail["effective_state"] == "rejected"
    assert rejected_detail["reason"] == "Not a dependency"
    assert rejected_detail["review_state"] == "rejected"

    rejected_graph = cli("graph", f"doc:{source_id}", "--effective-state", "rejected")["edges"]
    assert {row["edge_id"] for row in rejected_graph} == {rejected_edge_id}
    assert {row["edge_id"] for row in client.get("/api/graph", params={"scope": "docs"}).json()["edges"]} == active_edge_ids
    untyped = cli("search", "Beta", "--related-to", source_id)["hits"]
    rejected_typed = cli("search", "Beta", "--related-to", source_id, "--related-type", "depends_on")["hits"]
    active_typed = cli("search", "Beta", "--related-to", source_id, "--related-type", "references")["hits"]
    confirmed_typed = cli("search", "Gamma", "--related-to", source_id, "--related-type", "tests")["hits"]
    assert [row["doc_id"] for row in untyped] == [target_id]
    assert rejected_typed == []
    assert [row["doc_id"] for row in active_typed] == [target_id]
    assert [row["doc_id"] for row in confirmed_typed] == [confirmed_target_id]
