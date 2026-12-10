from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import openpyxl
import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.doc_utils import find_doc_dir, sha256_text
from kb_cli.core.extraction import publication, worker
from kb_cli.core.extraction.agent_adapter import AgentRunResult
from kb_cli.core.extraction.queue import get_job_status, jobs_db_path, submit_job
from kb_cli.core.extraction.validator import validate_candidate
from kb_cli.core.pipeline.meta import apply_meta_items
from kb_cli.core.search.index import run_index
from kb_cli.parsers import BaseParser
from kb_cli.parsers import base as parser_registry
from kb_cli.parsers.models import CodeSymbol, ParsedUnit, ParserContext
from kb_cli.web.app import create_app


def invoke(root: Path, *args: str, exit_code: int = 0) -> dict[str, Any]:
    result = CliRunner().invoke(app, ["--root", str(root), *args, "--json"])
    assert result.exit_code == exit_code, result.output
    return json.loads(result.output)["data"]


def read_meta(root: Path, doc_id: str) -> dict[str, Any]:
    doc = find_doc_dir(root, doc_id)
    assert doc is not None
    return json.loads((doc / "doc.meta.json").read_text(encoding="utf-8"))


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    invoke(root, "init")
    return root


def write_workbook(path: Path, *names: str) -> None:
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name in names:
        sheet = workbook.create_sheet(name)
        sheet.append(["Field", "Description"])
        sheet.append([name, "Data dictionary sample"])
    workbook.save(path)


@pytest.mark.parametrize(
    ("layout", "repo_url", "expected_url"),
    [
        ("standalone", "", "sources/git/example"),
        ("nested", "", "kb/sources/git/example"),
        ("standalone", "https://example.com/repo.git", "https://example.com/repo.git"),
    ],
)
def test_meta_git_repo_url_fallback(
    workspace: Path, tmp_path: Path, layout: str, repo_url: str, expected_url: str
) -> None:
    config_path = workspace / "kb-cli.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["layout"] = layout
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    staging_root = tmp_path / "staging"
    staged_doc = staging_root / "doc-example"
    staged_doc.mkdir(parents=True)
    payload = {
        "doc_id": "doc-example",
        "source_id": "example",
        "source_key": "example:doc.md",
        "source_type": "git",
        "repo_url": repo_url,
        "rel_path": "doc.md",
        "raw_path": "doc.md",
        "content_hash": "hash",
        "ingested_at": "2026-01-01T00:00:00Z",
        "category": "product_doc",
        "scenario": "data_dictionary",
        "parse_result": {"title": "Example", "summary": "Example"},
    }
    (staged_doc / "ingested.json").write_text(json.dumps(payload), encoding="utf-8")
    (staged_doc / "normalized.md").write_text("# Example\n", encoding="utf-8")

    apply_meta_items(workspace, changed=False, staging_root=staging_root, state={"sources": {}})

    assert read_meta(workspace, "doc-example")["source"]["git"]["repo_url"] == expected_url


@pytest.mark.parametrize("chunk_size", [1, 50])
def test_split_reconciles_identity_and_rejects_collisions(workspace: Path, tmp_path: Path, chunk_size: int) -> None:
    source = tmp_path / "inputs"
    source.mkdir()
    path = source / "dict.xlsx"
    # A second file forces parallel ingestion when chunk_size == 1.
    write_workbook(source / "other.xlsx", "Other")
    config_path = workspace / "kb-cli.yaml"
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    cfg["pipeline"] = {"chunk_size": chunk_size}
    config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    registry = {"version": "1.1", "sources": [{
        "source_id": "tables", "source_type": "local_dir", "path": str(source),
        "path_mappings": [{"glob": "**/*", "category": "product_doc", "scenario": "data_dictionary"}],
    }]}
    (workspace / "sources/registry.yaml").write_text(yaml.safe_dump(registry), encoding="utf-8")

    def sync_states() -> dict[str, tuple[str, str]]:
        metas = (workspace / "docs").glob("*/*/*/doc.meta.json")
        result = {}
        for file in metas:
            meta = json.loads(file.read_text(encoding="utf-8"))
            if Path(meta["source"]["raw_path"]).name == path.name:
                section = meta["source"]["source_section"]
                result[meta["doc_id"]] = (section, meta["governance"]["status"])
        return result

    write_workbook(path, "第一张")
    invoke(workspace, "pipeline", "run", "--all")
    parent_id = next(iter(sync_states()))
    write_workbook(path, "第一张", "第二张")
    invoke(workspace, "pipeline", "run", "--all")
    split = sync_states()
    assert split[parent_id][1] == "deprecated"
    first_id = next(doc_id for doc_id, info in split.items() if info == ("第一张", "draft"))
    second_id = next(doc_id for doc_id, info in split.items() if info == ("第二张", "draft"))

    write_workbook(path, "第二张", "第一张")
    invoke(workspace, "pipeline", "run", "--all")
    assert sync_states() == split
    write_workbook(path, "第二张")
    invoke(workspace, "pipeline", "run", "--all")
    reduced = sync_states()
    assert reduced[first_id][1] == "deprecated"
    assert reduced[second_id] == ("第二张", "draft")
    assert reduced[parent_id][1] == "deprecated"

    write_workbook(path, "A B", "A-B")
    result = invoke(workspace, "pipeline", "run", "--all", exit_code=1)
    assert "unique non-empty keys" in result["ingest"]["failed"][0]["error"]
    assert sync_states() == reduced

    write_workbook(path, "New standalone sheet")
    invoke(workspace, "pipeline", "run", "--all")
    assert sync_states()[parent_id] == ("New standalone sheet", "draft")
    assert sync_states()[second_id][1] == "deprecated"
    invoke(workspace, "review", parent_id, "--status", "deprecated")
    write_workbook(path, "Renamed standalone sheet")
    invoke(workspace, "pipeline", "run", "--all")
    assert sync_states()[parent_id] == ("Renamed standalone sheet", "deprecated")


def test_unknown_configured_parser_fails_before_staging(workspace: Path, tmp_path: Path) -> None:
    taxonomy_file = workspace / "rules/taxonomy.yaml"
    taxonomy = yaml.safe_load(taxonomy_file.read_text(encoding="utf-8"))
    scenario = taxonomy["categories"]["product_doc"]["scenarios"]["requirement_spec"]
    scenario["parsers"] = [{"parser": "unregistered_document", "formats": [".md"]}]
    taxonomy_file.write_text(yaml.safe_dump(taxonomy), encoding="utf-8")
    source = tmp_path / "document.md"
    source.write_text("# Requirement\n\nA safe example.\n", encoding="utf-8")
    result = CliRunner().invoke(app, [
        "--root", str(workspace), "ingest", "--path", str(source), "--type", "product_doc/requirement_spec", "--json",
    ])
    assert result.exit_code != 0
    assert json.loads(result.output)["errors"][0]["code"] == "PARSER_NOT_FOUND"
    assert list((workspace / "sources/staging").glob("*/ingested.json")) == []


def test_rebuild_uses_registered_public_parser(workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class ExampleParser(BaseParser):
        name = "example_code"
        supported_extensions = (".py",)

        def parse(self, raw_path: Path, context: ParserContext) -> list[ParsedUnit]:
            text = raw_path.read_text(encoding="utf-8")
            symbol = CodeSymbol(
                "example-symbol", context.doc_id, context.source_id, context.commit_sha, context.rel_path,
                "python", "function", "example", "example", "def example()", 1, 2,
            )
            return [ParsedUnit(None, "Example function", "An example function.", text, sha256_text(text), symbols=[symbol])]

    monkeypatch.setitem(parser_registry._PARSER_REGISTRY, ExampleParser.name, ExampleParser())
    taxonomy_file = workspace / "rules/taxonomy.yaml"
    taxonomy = yaml.safe_load(taxonomy_file.read_text(encoding="utf-8"))
    code_types = taxonomy["categories"]["code"]["scenarios"]
    scenario = next(
        key for key, cfg in code_types.items()
        if any(p.get("parser") == "code_python" for p in (cfg.get("parsers") or []))
    )
    code_types[scenario]["parsers"] = [{"parser": ExampleParser.name, "formats": [".py"]}]
    taxonomy_file.write_text(yaml.safe_dump(taxonomy), encoding="utf-8")
    source = tmp_path / "example.py"
    source.write_text("def example():\n    return 1\n", encoding="utf-8")
    invoke(workspace, "ingest", "--path", str(source), "--type", f"code/{scenario}", "--doc", "doc-code")
    invoke(workspace, "normalize", "--doc", "doc-code")
    invoke(workspace, "meta", "--doc", "doc-code")
    assert run_index(workspace, rebuild=True)["code_symbols"] == 1
    shutil.rmtree(workspace / "sources/staging/doc-code")
    assert run_index(workspace, rebuild=True)["code_symbols"] == 1


@pytest.fixture
def extraction_docs(workspace: Path, tmp_path: Path) -> Path:
    config_path = workspace / "kb-cli.yaml"
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    cfg["extraction"] = {"profiles": {
        "original": {"agent": "pi", "max_attempts": 1, "startup_prompt": "Extract rules."},
        "replacement": {"agent": "pi", "startup_prompt": "Extract replacement rules."},
    }}
    config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    for doc_id in ("doc-primary", "doc-secondary", "doc-reference"):
        source = tmp_path / f"{doc_id}.md"
        source.write_text(f"# {doc_id}\n\nA document with a source statement.\n", encoding="utf-8")
        invoke(workspace, "ingest", "--path", str(source), "--type", "product_doc/requirement_spec", "--doc", doc_id)
        invoke(workspace, "normalize", "--doc", doc_id)
        invoke(workspace, "meta", "--doc", doc_id)
    run_index(workspace, rebuild=True)
    return workspace


def mock_agent(*, with_reference: bool = False, **kwargs: Any) -> AgentRunResult:
    snapshot = kwargs["snapshot_dir"]
    input_id = "ref_doc-reference" if with_reference else "primary"
    quote = (snapshot / "inputs" / f"{input_id}.md").read_text(encoding="utf-8").splitlines()[0]
    candidate = {
        "schema_version": "1.0",
        "items": [{"kind": "fact", "title": "Extracted fact", "content": "A documented statement.",
                   "evidences": [{"input_id": input_id, "start_line": 1, "end_line": 1, "quote": quote}]}],
        "suggested_relations": [{"type": "references", "target_doc_id": "doc-reference"}],
    }
    return AgentRunResult(candidate, [], "")


def test_cli_and_web_merge_publish_same_metadata(extraction_docs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = extraction_docs
    monkeypatch.setattr(worker, "run_agent", mock_agent)
    results = []
    with TestClient(create_app(workspace, start_builtin_worker=False)) as client:
        for via_web, doc_id in ((False, "doc-primary"), (True, "doc-secondary")):
            # Introduce human body divergence so extraction transitions to pending_merge.
            rev0 = read_meta(workspace, doc_id)["governance"]["revision"]
            edit_resp = client.put(
                f"/api/docs/{doc_id}",
                json={"content": f"# {doc_id}\n\nHuman edited body.\n", "expected_revision": rev0},
            )
            assert edit_resp.status_code == 200, edit_resp.text
            job = submit_job(workspace, doc_id=doc_id, profile_id="original")
            assert worker.process_one_job(workspace, worker_id="worker-merge")["status"] == "pending_merge"
            rev = read_meta(workspace, doc_id)["governance"]["revision"]
            if via_web:
                response = client.post(f"/api/docs/{doc_id}/merge", json={
                    "job_id": job["job_id"], "action": "accept_candidate", "expected_revision": rev,
                })
                assert response.status_code == 200, response.text
            else:
                invoke(workspace, "merge", doc_id, "--job", job["job_id"], "--expected-revision", str(rev))
            meta = read_meta(workspace, doc_id)
            provenance = meta["extraction"]["last_applied"]
            assert provenance["profile_id"] == "original"
            assert provenance["job_id"] == job["job_id"]
            assert meta["relations"] == [{"type": "references", "target_doc_id": "doc-reference", "status": "draft"}]
            results.append(set(provenance))
    assert results[0] == results[1]


@pytest.mark.parametrize("remote_claim", [False, True])
def test_index_retry_reuses_published_revision(
    extraction_docs: Path, monkeypatch: pytest.MonkeyPatch, remote_claim: bool,
) -> None:
    workspace = extraction_docs
    agent_calls = 0

    def generate(**kwargs: Any) -> AgentRunResult:
        nonlocal agent_calls
        agent_calls += 1
        return mock_agent(**kwargs)

    def fail_index(*args: Any, **kwargs: Any) -> None:
        raise OSError("Transient index error")

    monkeypatch.setattr(worker, "run_agent", generate)
    job = submit_job(workspace, doc_id="doc-primary", profile_id="original")
    with monkeypatch.context() as patch:
        patch.setattr(publication, "run_index", fail_index)
        result = worker.process_one_job(workspace, worker_id="worker-publish")
    assert result["status"] == "queued"
    assert result["phase"] == "index"
    assert get_job_status(workspace, job["job_id"])["error_code"] == "INDEX_REFRESH_PENDING"
    with TestClient(create_app(workspace, start_builtin_worker=False)) as client:
        response = client.post(f"/api/extraction/jobs/{job['job_id']}/cancel")
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "JOB_PUBLISH_CONFLICT"
    committed_metadata = read_meta(workspace, job["doc_id"])
    assert committed_metadata["extraction"]["last_applied"]["job_id"] == job["job_id"]
    with sqlite3.connect(jobs_db_path(workspace)) as conn:
        conn.execute("UPDATE extraction_jobs SET available_at = '' WHERE job_id = ?", (job["job_id"],))

    if remote_claim:
        with TestClient(create_app(workspace, start_builtin_worker=False)) as client:
            response = client.post("/api/extraction/workers/claim", json={"worker_id": "remote-index"})
            assert response.json() == {"job": None}
    else:
        assert worker.process_one_job(workspace, worker_id="worker-publish")["status"] == "succeeded"
    status = get_job_status(workspace, job["job_id"])
    assert status["status"] == "succeeded"
    assert status["attempt"] == 1
    assert read_meta(workspace, job["doc_id"]) == committed_metadata
    assert agent_calls == 1


def test_profile_switch_and_existing_explicit_reference(
    extraction_docs: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = extraction_docs
    monkeypatch.setattr(worker, "run_agent", mock_agent)
    submit_job(workspace, doc_id="doc-reference", profile_id="original")
    assert worker.process_one_job(workspace, worker_id="worker-reference")["status"] == "succeeded"

    monkeypatch.setattr(worker, "run_agent", lambda **kwargs: mock_agent(with_reference=True, **kwargs))
    submit_job(workspace, doc_id="doc-primary", profile_id="original", ref_doc_ids=["doc-reference"])
    assert worker.process_one_job(workspace, worker_id="worker-reference")["status"] == "succeeded"

    current = submit_job(workspace, doc_id="doc-primary", profile_id="original", skip_if_current=True)
    assert current["reason"] == "already_current"
    with TestClient(create_app(workspace, start_builtin_worker=False)) as client:
        current_doc = client.get("/api/docs/doc-primary").json()
        assert current_doc["llm_processing_state"] == "current"
        submitted = client.post("/api/extraction/jobs", json={
            "docs": [{"doc_id": "doc-primary", "expected_revision": current_doc["meta"]["governance"]["revision"]}],
            "profile_id": "replacement",
        })
        assert submitted.json()["results"][0]["outcome"] == "queued"

    submit_job(workspace, doc_id="doc-secondary", profile_id="original")
    monkeypatch.setattr(worker, "run_agent", mock_agent)
    worker.process_one_job(workspace, worker_id="worker-reference")
    worker.process_one_job(workspace, worker_id="worker-reference")
    config_file = workspace / "kb-cli.yaml"
    config = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    config["extraction"]["profiles"]["original"]["agent"] = "icode"
    config_file.write_text(yaml.safe_dump(config), encoding="utf-8")
    assert submit_job(workspace, doc_id="doc-secondary", profile_id="original", skip_if_current=True)["accepted"]


def test_custom_parser_routing_without_core_allowlist(workspace: Path) -> None:
    from kb_cli.core.doc_utils import sha256_text
    from kb_cli.core.pipeline.ingest import ingest_items
    from kb_cli.core.pipeline.normalize import normalize_items
    from kb_cli.core.pipeline.sync import sync_sources
    from kb_cli.parsers.base import _PARSER_REGISTRY, TextBaseParser, register_parser
    from kb_cli.parsers.models import ParsedUnit

    class CustomProtoParser(TextBaseParser):
        name = "custom_protox"
        supported_extensions = (".protox",)
        extension_languages = {".protox": "protobuf"}

        def parse_text(self, raw_text: str, context: ParserContext) -> list[ParsedUnit]:
            return [
                ParsedUnit(
                    sub_key=None,
                    title="OrderProto",
                    summary="Custom protox schema definition for order messages.",
                    content=raw_text,
                    content_hash=sha256_text(raw_text),
                    content_kind="plain_text",
                    tags=["protox"],
                )
            ]

    register_parser(CustomProtoParser())
    try:
        ws = workspace
        tax_path = ws / "rules" / "taxonomy.yaml"
        tax = yaml.safe_load(tax_path.read_text(encoding="utf-8"))
        tax["categories"]["other"]["scenarios"]["protox_schema"] = {
            "label": "Custom Protox",
            "parsers": [{"parser": "custom_protox"}],
            "template": "templates/doc_config_release.md",
            "default_tags": ["domain:config"],
        }
        tax_path.write_text(yaml.safe_dump(tax, allow_unicode=True), encoding="utf-8")

        src_dir = ws / "sources" / "files" / "proto"
        src_dir.mkdir(parents=True)
        (src_dir / "order.protox").write_text("syntax = \"proto3\";\nmessage Order { string id = 1; }\n", encoding="utf-8")

        reg = {
            "version": "1.1",
            "sources": [
                {
                    "source_id": "proto-src",
                    "source_type": "local_dir",
                    "path": "sources/files/proto",
                    "path_mappings": [{"glob": "**/*", "doc_type": "other/protox_schema"}],
                }
            ],
        }
        (ws / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

        sync_rep = sync_sources(ws)
        assert sync_rep["total_queued"] == 1
        assert sync_rep["sources"][0]["unsupported"] == []

        ing_rep = ingest_items(ws)
        assert ing_rep["processed"] == 1
        did = ing_rep["doc_ids"][0]
        ing_payload = json.loads((ws / "sources" / "staging" / did / "ingested.json").read_text(encoding="utf-8"))
        assert ing_payload["parser_name"] == "custom_protox"

        normalize_items(ws)
        doc_md = (ws / "sources" / "staging" / did / "normalized.md").read_text(encoding="utf-8")
        assert "```protobuf\n" in doc_md
    finally:
        _PARSER_REGISTRY.pop("custom_protox", None)


def test_candidate_version_and_types_are_checked() -> None:
    valid = {"items": [{"kind": "open_question", "title": "Question", "content": "Input needed."}]}
    assert validate_candidate(valid, {}) == []
    assert "schema_version" in validate_candidate({**valid, "schema_version": "99"}, {})[0]
    item = {**valid["items"][0], "kind": [], "title": {"text": "Question"}, "content": 999, "evidences": {}}
    errors = validate_candidate({"items": [item]}, {})
    assert len(errors) == 4
