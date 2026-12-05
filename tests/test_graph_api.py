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
from kb_cli.core.doc_utils import make_doc_id, normalize_source_key
from kb_cli.core.pipeline.runner import process_sync_chunk, run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.core.pipeline.sync import sync_sources
from kb_cli.core.search.index import run_index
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
    })
    assert created.status_code == 200, created.text
    second = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"}).json()
    edge = second["edges"][0]
    assert set(edge["origins"]) == {"markdown", "editorial"}
    assert {item["origin"] for item in edge["evidence"]} == {"markdown", "editorial"}
    editorial = next(item for item in edge["evidence"] if item["origin"] == "editorial")
    assert editorial["note"] == "Reviewed context"

    edited = client.post("/api/knowledge/edges", json={
        "source_doc_id": origin_id, "target_doc_id": target_id, "predicate": "references",
        "action": "edit", "note": "Clarified context", "reason": "Improve explanation",
    })
    assert edited.status_code == 200, edited.text
    edited_data = client.get("/api/knowledge/edges", params={"node_id": f"doc:{origin_id}", "direction": "out"}).json()
    assert edited_data["edges"][0]["note"] == "Clarified context"

    withdrawn = client.post("/api/knowledge/edges", json={
        "source_doc_id": origin_id, "target_doc_id": target_id, "predicate": "references",
        "action": "withdraw", "reason": "Editorial support withdrawn",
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
    })
    assert added.status_code == 200, added.text
    confirmed = client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()
    assert len(confirmed["edges"]) == 1
    assert confirmed["edges"][0]["effective_state"] == "active"
    assert confirmed["edges"][0]["review_state"] == "draft"

    rejected = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "references",
        "action": "reject", "reason": "Evidence does not support this link",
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
    })
    assert confirmed_again.status_code == 200, confirmed_again.text
    active = client.get("/api/knowledge/edges", params={"node_id": f"doc:{source_id}", "direction": "out"}).json()["edges"]
    assert active[0]["effective_state"] == "active"
    assert active[0]["review_state"] == "confirmed"


def test_pending_relation_notes_and_rebuild(tmp_path: Path) -> None:
    ws, doc_ids = _setup_workspace(tmp_path)
    source_id, target_id = doc_ids
    client = _client(ws, tmp_path)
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
        "action": "confirm",
    }).status_code == 409

    config_path.write_text(config_path.read_text(encoding="utf-8").replace("allow_draft_unlock: false", "allow_draft_unlock: true"), encoding="utf-8")
    reviewed = client.post("/api/knowledge/edges", json={
        "source_doc_id": source_id, "target_doc_id": target_id, "predicate": "depends_on",
        "action": "confirm",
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
        "action": "confirm",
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
        "action": "confirm",
    })
    assert review.status_code == 200, review.text
    reviewed = client.get("/api/knowledge/edges", params={
        "node_id": edge["source_node_id"], "direction": "out", "predicate": "declares", "review_state": "confirmed",
    }).json()["edges"]
    assert any(item["edge_id"] == edge["edge_id"] for item in reviewed)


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
