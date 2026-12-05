"""Tests for the relationship / CodeGraph visualization API."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from kb_cli.core.config import init_workspace
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.core.search.index import run_index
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
        json={"target_doc_id": target_id, "relation_type": "references", "note": "manual"},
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
        json={"target_doc_id": doc_ids[1], "relation_type": "references"},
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

    # Confirm A -> B
    confirm_resp = client.post(
        f"/api/docs/{doc_a}/relations",
        json={"target_doc_id": doc_b, "relation_type": "references", "status": "confirmed"},
    )
    assert confirm_resp.status_code == 200

    # Delete B -> A and verify it stays deleted (not resurrected by single-doc index)
    del_resp = client.delete(
        f"/api/docs/{doc_b}/relations",
        params={"target_doc_id": doc_a, "relation_type": "references"},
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
