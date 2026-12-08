"""Query-layer behaviour of the unified knowledge graph: bounded paths and bounded edges."""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.config import init_workspace
from kb_cli.core.db import ensure_index_schema, upsert_rows
from kb_cli.core.models.index import GraphEdge, GraphEvidence, IndexMeta
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.core.search.knowledge_graph import EDGE_QUERY_LIMIT, query_edges, query_paths, stable_node_edge_id
from kb_cli.web.app import create_app

# SQLite's variable limit on common builds; one placeholder per matched edge used to exceed it.
SQL_VARIABLE_LIMIT = 32766


def _graph(tmp_path: Path) -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)()
    with session.begin():
        ensure_index_schema(session, tmp_path)
        upsert_rows(
            session,
            IndexMeta,
            [{"key": "graph_projection_state", "value": "ready"}],
            conflict_cols=["key"],
        )
    return session


def _add_edge(session: Session, source: str, target: str, *, predicate: str = "references", actor: str | None = None) -> None:
    edge_id = stable_node_edge_id(source, predicate, target)
    meta = {
        "edge_id": edge_id, "source_node_id": source, "predicate": predicate, "target_node_id": target,
        "resolution_state": "resolved", "review_state": "confirmed" if actor else "draft", "effective_state": "active",
        "origins": ["markdown"], "updated_at": None, "note": None,
        "actor": {"actor_id": actor} if actor else None, "reason": None,
    }
    session.add(
        GraphEdge(
            edge_id=edge_id,
            source_node_id=source,
            predicate=predicate,
            target_node_id=target,
            resolution_state="resolved",
            review_state=meta["review_state"],
            effective_state="active",
            origins_json='["markdown"]',
            updated_at=None,
            edge_json=json.dumps(meta),
        )
    )
    session.add(
        GraphEvidence(
            evidence_id=f"{edge_id}:ev",
            edge_id=edge_id,
            origin="markdown",
            producer="p",
            source_revision=None,
            locator_json="{}",
            evidence_json=json.dumps({"evidence_id": f"{edge_id}:ev", "origin": "markdown"}),
        )
    )
    session.flush()


def _node_paths(result: dict[str, Any]) -> list[tuple[str, ...]]:
    return [tuple(path["node_ids"]) for path in result["paths"]]


def _reference_paths(edges: list[tuple[str, str]], start: str, *, direction: str = "out", depth_limit: int) -> list[tuple[str, ...]]:
    """Enumerate simple paths breadth-first with neighbours in edge-ID order, independently of the query."""
    adjacency: dict[str, list[tuple[str, str]]] = {}
    for source, target in edges:
        edge_id = stable_node_edge_id(source, "references", target)
        if direction in ("out", "both"):
            adjacency.setdefault(source, []).append((edge_id, target))
        if direction in ("in", "both"):
            adjacency.setdefault(target, []).append((edge_id, source))
    for entries in adjacency.values():
        entries.sort()
    queue = deque([(start, (start,))])
    paths: list[tuple[str, ...]] = []
    while queue:
        node, path = queue.popleft()
        if len(path) > 1:
            paths.append(path)
        if len(path) - 1 >= depth_limit:
            continue
        for _, next_node in adjacency.get(node, []):
            if next_node not in path:
                queue.append((next_node, (*path, next_node)))
    return paths


def test_path_budget_counts_returned_paths(tmp_path: Path) -> None:
    conn = _graph(tmp_path)
    fan_out = [("doc:s", f"doc:{name}") for name in "abcde"]
    for source, target in fan_out:
        _add_edge(conn, source, target)
    every_path = _reference_paths(fan_out, "doc:s", depth_limit=1)

    def outcomes(**options: Any) -> tuple[int, bool]:
        result = query_paths(conn, start_node_id="doc:s", **options)
        return (len(result["paths"]), result["truncated"])

    # A hub whose fan-out reaches the budget keeps every direct edge as a path.
    assert (outcomes(max_depth=1, budget=4), outcomes(max_depth=1, budget=5), outcomes(max_depth=1, budget=9)) == ((4, True), (5, True), (5, False))
    assert _node_paths(query_paths(conn, start_node_id="doc:s", max_depth=1, budget=4)) == every_path[:4]
    assert query_paths(conn, start_node_id="doc:s", max_depth=1, budget=1)["paths"][0]["edges"][0]["evidence"][0]["origin"] == "markdown"

    # The depth bound is declared by the caller and is not reported as truncation.
    chain = _graph(tmp_path)
    chain_edges = [("doc:s", "doc:a"), ("doc:a", "doc:b"), ("doc:b", "doc:c")]
    for source, target in chain_edges:
        _add_edge(chain, source, target)
    shallow = query_paths(chain, start_node_id="doc:s", max_depth=1)
    assert (_node_paths(shallow), shallow["truncated"]) == ([("doc:s", "doc:a")], False)
    assert _node_paths(query_paths(chain, start_node_id="doc:s", max_depth=3)) == _reference_paths(chain_edges, "doc:s", depth_limit=3)


def test_path_query_lists_shortest_paths_first_without_duplicates(tmp_path: Path) -> None:
    conn = _graph(tmp_path)
    edges = [("doc:s", "doc:a"), ("doc:s", "doc:b"), ("doc:a", "doc:c"), ("doc:b", "doc:c"), ("doc:c", "doc:d")]
    for source, target in edges:
        _add_edge(conn, source, target)

    forward = query_paths(conn, start_node_id="doc:s", max_depth=3)

    assert _node_paths(forward) == _reference_paths(edges, "doc:s", depth_limit=3)
    assert [len(path) - 1 for path in _node_paths(forward)] == [1, 1, 2, 2, 3, 3]
    assert forward["truncated"] is False

    # Both endpoints of an edge get expanded when edges may be walked backwards;
    # each simple path is still listed exactly once.
    both = query_paths(conn, start_node_id="doc:s", max_depth=3, direction="both")
    backwards = [path["node_ids"] for path in both["paths"] if any(edge.get("traversed_reverse") for edge in path["edges"])]

    assert _node_paths(both) == _reference_paths(edges, "doc:s", direction="both", depth_limit=3)
    assert len(set(_node_paths(both))) == len(both["paths"]) == 8
    assert sorted(tuple(nodes) for nodes in backwards) == [("doc:s", "doc:a", "doc:c", "doc:b"), ("doc:s", "doc:b", "doc:c", "doc:a")]
    assert both["truncated"] is False


def test_path_query_reads_only_the_neighbourhood(tmp_path: Path) -> None:
    conn = _graph(tmp_path)
    for source, target in (
        ("doc:s", "doc:a"), ("doc:a", "doc:b"), ("doc:b", "doc:c"), ("doc:c", "doc:d"),
        ("doc:x", "doc:y"), ("doc:y", "doc:z"),
    ):
        _add_edge(conn, source, target)
    from sqlalchemy import event

    statements: list[str] = []

    def _trace(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(conn.bind, "before_cursor_execute", _trace)
    try:
        result = query_paths(conn, start_node_id="doc:s", max_depth=2)
    finally:
        event.remove(conn.bind, "before_cursor_execute", _trace)

    assert _node_paths(result) == [("doc:s", "doc:a"), ("doc:s", "doc:a", "doc:b")]
    assert all(edge["evidence"] for path in result["paths"] for edge in path["edges"])
    # Every read is restricted to a frontier or to the returned edges; nothing scans a table whole.
    edge_reads = [sql for sql in statements if "FROM graph_edges" in sql]
    evidence_reads = [sql for sql in statements if "FROM graph_evidence" in sql]
    assert edge_reads and all("_node_id IN (" in sql for sql in edge_reads)
    assert evidence_reads and all("edge_id IN (" in sql for sql in evidence_reads)


def test_edge_query_is_bounded_and_reports_truncation(tmp_path: Path) -> None:
    conn = _graph(tmp_path)
    for index in range(40):
        _add_edge(conn, "doc:s", f"doc:t{index:02d}")
    for index in range(3):
        _add_edge(conn, "doc:small", f"doc:t{index:02d}")

    everything = query_edges(conn, limit=25)
    assert (len(everything["edges"]), everything["truncated"]) == (25, True)
    assert [edge["edge_id"] for edge in everything["edges"]] == sorted(edge["edge_id"] for edge in everything["edges"])
    assert everything["edges"][0]["evidence"][0]["origin"] == "markdown"

    small = query_edges(conn, node_id="doc:small", direction="out", limit=25)
    assert (len(small["edges"]), small["truncated"]) == (3, False)

    # The origin filter applies before the cut, so it cannot hide a matching edge.
    markdown = query_edges(conn, node_id="doc:s", direction="out", origins=["markdown"], limit=25)
    assert (len(markdown["edges"]), markdown["truncated"]) == (25, True)
    assert all([item["origin"] for item in edge["evidence"]] == ["markdown"] for edge in markdown["edges"])
    assert query_edges(conn, node_id="doc:s", direction="out", origins=["ast"], limit=25) == {
        "edges": [], "truncated": False, "degraded_sources": [],
    }


def test_edge_query_filters_by_actor_before_the_cut(tmp_path: Path) -> None:
    conn = _graph(tmp_path)
    for index in range(10):
        _add_edge(conn, "doc:s", f"doc:t{index}", actor="alice" if index % 2 == 0 else None)

    result = query_edges(conn, node_id="doc:s", direction="out", actor_id="alice", limit=3)

    assert (len(result["edges"]), result["truncated"]) == (3, True)
    assert {edge["actor"]["actor_id"] for edge in result["edges"]} == {"alice"}


def test_edge_query_survives_more_matches_than_sqlite_allows_variables(tmp_path: Path) -> None:
    conn = _graph(tmp_path)
    total = SQL_VARIABLE_LIMIT + 1
    upsert_rows(
        conn,
        GraphEdge,
        [
            {
                "edge_id": f"edge_{index}",
                "source_node_id": f"sym:s{index}",
                "predicate": "calls",
                "target_node_id": f"sym:t{index}",
                "resolution_state": "resolved",
                "review_state": "draft",
                "effective_state": "active",
                "origins_json": '["ast"]',
                "updated_at": None,
                "edge_json": json.dumps(
                    {
                        "edge_id": f"edge_{index}",
                        "source_node_id": f"sym:s{index}",
                        "predicate": "calls",
                        "target_node_id": f"sym:t{index}",
                        "effective_state": "active",
                    }
                ),
            }
            for index in range(total)
        ],
        conflict_cols=["edge_id"],
    )
    upsert_rows(
        conn,
        GraphEvidence,
        [
            {
                "evidence_id": f"edge_{index}:ev",
                "edge_id": f"edge_{index}",
                "origin": "ast",
                "producer": "p",
                "source_revision": None,
                "locator_json": "{}",
                "evidence_json": json.dumps({"evidence_id": f"edge_{index}:ev", "origin": "ast"}),
            }
            for index in range(total)
        ],
        conflict_cols=["evidence_id"],
    )

    everything = query_edges(conn)
    assert (len(everything["edges"]), everything["truncated"]) == (EDGE_QUERY_LIMIT, True)
    assert everything["edges"][0]["evidence"][0]["origin"] == "ast"

    narrowed = query_edges(conn, node_id="sym:s1", direction="both")
    assert ([edge["edge_id"] for edge in narrowed["edges"]], narrowed["truncated"]) == (["edge_1"], False)


def _workspace(tmp_path: Path) -> tuple[Path, TestClient]:
    ws = tmp_path / "ws"
    init_workspace(ws)
    source = tmp_path / "source"
    source.mkdir()
    (source / "hub.md").write_text("# Hub\n\n[A](a.md) [B](b.md)\n", encoding="utf-8")
    (source / "a.md").write_text("# A\n\n[C](c.md)\n", encoding="utf-8")
    (source / "b.md").write_text("# B\n\nBeta content.\n", encoding="utf-8")
    (source / "c.md").write_text("# C\n\nC content.\n", encoding="utf-8")
    add_source(ws, source_id="docs", source_type="local_dir", path=str(source), category="product_doc", scenario="requirement_spec")
    run_pipeline(ws, source_id="docs")
    return ws, TestClient(create_app(ws, static_dir=tmp_path / "static"))


def _doc_id(ws: Path, title: str) -> str:
    metas = [json.loads(path.read_text(encoding="utf-8")) for path in (ws / "kb" / "docs").glob("*/*/*/doc.meta.json")]
    return next(meta["doc_id"] for meta in metas if meta["title"] == title)


def test_path_results_match_across_cli_and_web(tmp_path: Path) -> None:
    ws, client = _workspace(tmp_path)
    hub, a, c = (f"doc:{_doc_id(ws, title)}" for title in ("Hub", "A", "C"))

    cli_result = CliRunner().invoke(app, ["--root", str(ws), "graph", hub, "--depth", "2", "--json"])
    assert cli_result.exit_code == 0, cli_result.output
    cli_data = json.loads(cli_result.output)["data"]
    web = client.get("/api/knowledge/paths", params={"start_node_id": hub, "max_depth": 2}).json()

    # Hub -> A -> C is listed after both one-edge paths and carries evidence on every edge.
    assert _node_paths(cli_data) == _node_paths(web)
    assert [(len(path["edges"]), all(edge["evidence"] for edge in path["edges"])) for path in cli_data["paths"]] == [(1, True), (1, True), (2, True)]
    assert cli_data["paths"][2]["node_ids"] == [hub, a, c]
    assert set(cli_data) == {"paths", "truncated", "degraded_sources"}
    assert set(web) == {"paths", "truncated", "degraded_sources", "warnings"}
    assert (cli_data["truncated"], web["truncated"]) == (False, False)


def test_edge_results_match_across_cli_and_web(tmp_path: Path) -> None:
    ws, client = _workspace(tmp_path)
    hub = f"doc:{_doc_id(ws, 'Hub')}"

    cli_result = CliRunner().invoke(app, ["--root", str(ws), "graph", hub, "--direction", "out", "--json"])
    assert cli_result.exit_code == 0, cli_result.output
    cli_data = json.loads(cli_result.output)["data"]
    web = client.get("/api/knowledge/edges", params={"node_id": hub, "direction": "out"}).json()

    def edge_key(edge: dict[str, Any]) -> tuple[Any, ...]:
        return (edge["edge_id"], edge["predicate"], edge["target_node_id"], edge["effective_state"], edge["evidence"])

    assert [edge_key(edge) for edge in cli_data["edges"]] == [edge_key(edge) for edge in web["edges"]]
    assert len(cli_data["edges"]) == 2
    assert {"edges", "truncated", "degraded_sources"} <= set(cli_data)
    assert {"edges", "truncated", "degraded_sources", "warnings", "node_version"} <= set(web)
    assert (cli_data["truncated"], web["truncated"]) == (False, False)


def test_inferred_shared_entities_skip_ubiquitous_boilerplate(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)
    src = tmp_path / "src"
    src.mkdir()
    # 25 docs all share YOUR_MODEL (ubiquitous boilerplate > max(20, 5%)), while only 2 share RARE_BENCHMARK_XYZ.
    for i in range(25):
        extra = "RARE_BENCHMARK_XYZ" if i < 2 else ""
        (src / f"bench_{i}.md").write_text(
            f"# Bench {i}\n\nUse `YOUR_MODEL` with `OPENAI_API_COMPAT_URL`. {extra}\n",
            encoding="utf-8",
        )
    add_source(ws, source_id="docs", source_type="local_dir", path=str(src), category="product_doc", scenario="requirement_spec")
    run_pipeline(ws, source_id="docs")

    client = TestClient(create_app(ws))
    # bench_0 and bench_1 share RARE_BENCHMARK_XYZ -> connected; bench_0 and bench_2 only share YOUR_MODEL -> not connected.
    g = client.get("/api/graph", params={"scope": "docs"}).json()
    assert len(g["edges"]) == 2  # bidirectional inferred references between bench_0 and bench_1

