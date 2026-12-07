"""Tests for the unified tagging system: taxonomy, rule/AST/LLM tags, index, query, CLI."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import yaml
import pytest
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.config import load_taxonomy
from kb_cli.core.tags import (
    derive_rule_tags,
    effective_tags,
    expand_preset,
    list_tag_catalog,
    normalize_tag,
    normalize_tags,
    scenario_defaults,
    validate_tag,
)

runner = CliRunner()


def _init(ws: Path) -> None:
    res = runner.invoke(app, ["init", "--dir", str(ws), "--no-skills"])
    assert res.exit_code == 0, res.output


def _ingest(ws: Path, path: Path, doc_type: str) -> list[str]:
    res = runner.invoke(app, ["--root", str(ws), "ingest", "--path", str(path), "--type", doc_type, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.output)["data"]["doc_ids"]


def _run(ws: Path, *args: str) -> dict[str, Any]:
    res = runner.invoke(app, ["--root", str(ws), *args, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.output)["data"]


def _doc_meta(ws: Path, doc_id: str) -> dict[str, Any]:
    matches = list((ws / "kb" / "docs").glob(f"*/*/{doc_id}/doc.meta.json"))
    assert matches, f"doc {doc_id} not found"
    return json.loads(matches[0].read_text(encoding="utf-8"))


def _pipeline(ws: Path, files: dict[str, tuple[str, str]]) -> list[str]:
    """ingest -> normalize -> meta -> index for the given {filename: (text, doc_type)} files."""
    _init(ws)
    src = ws / "sources"
    src.mkdir(parents=True, exist_ok=True)
    doc_ids: list[str] = []
    for name, (text, doc_type) in files.items():
        target = src / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        doc_ids.extend(_ingest(ws, target, doc_type))
    _run(ws, "normalize", "--all")
    _run(ws, "meta", "--all")
    _run(ws, "index")
    return doc_ids


def test_alias_resolution_and_topic_coercion() -> None:
    taxonomy = load_taxonomy(Path("/nonexistent"))
    assert normalize_tag("运维", taxonomy) == "role:ops"
    assert normalize_tag("运维视角", taxonomy) == "role:ops"
    assert normalize_tag("Clock Skew", taxonomy) == "topic:clock_skew"
    assert normalize_tag("OPS:Config", taxonomy) == "ops:config"
    assert normalize_tag("", taxonomy) is None

    ok, norm, reason = validate_tag("ops:config", taxonomy)
    assert ok and norm == "ops:config" and reason is None
    ok, _norm, reason = validate_tag("role:unknown_role", taxonomy)
    assert not ok and "not an allowed value" in (reason or "")


def test_scenario_defaults_and_preset_expansion() -> None:
    taxonomy = load_taxonomy(Path("/nonexistent"))
    tags = scenario_defaults(taxonomy, "release", "deploy_log")
    assert "role:ops" in tags
    tags = scenario_defaults(taxonomy, "product_doc", "requirement_spec")
    assert "role:req" in tags

    ops = expand_preset("ops", taxonomy, {})
    assert ops["tags"] == ["role:ops"]
    assert "stage:deprecated" in ops["exclude_tags"]

    overridden = expand_preset("ops", taxonomy, {"search": {"presets": {"ops": {"tags": ["role:dev"]}}}})
    assert overridden["tags"] == ["role:dev"]


def test_perspective_presets_cover_role_chain_in_order(tmp_path: Path) -> None:
    """Perspectives must cover 需求分析/编码/测试/运维 and be listed in that exact order."""
    ws = tmp_path / "ws"
    _init(ws)

    catalog = list_tag_catalog(ws)
    names = [p["name"] for p in catalog["presets"]]
    labels = [p["label"] for p in catalog["presets"]]

    assert {"req", "dev", "test", "ops"} <= set(names)
    # Canonical order first; custom presets would follow after these four.
    assert names[:4] == ["req", "dev", "test", "ops"]
    assert labels[:4] == ["需求分析视角", "编码视角", "测试视角", "运维视角"]

    tags_by_name = {p["name"]: p["tags"] for p in catalog["presets"]}
    assert tags_by_name["req"] == ["role:req"]
    assert tags_by_name["dev"] == ["role:dev"]
    assert tags_by_name["test"] == ["role:test"]
    assert tags_by_name["ops"] == ["role:ops"]
    for preset in catalog["presets"]:
        assert "stage:deprecated" in preset["exclude_tags"]

    # Unknown-preset errors list the same canonical order, so agents can read it directly.
    with pytest.raises(ValueError) as exc_info:
        expand_preset("nope", load_taxonomy(ws), {})
    assert "req, dev, test, ops" in str(exc_info.value)


def test_preset_order_follows_declared_and_canonical_order(tmp_path: Path) -> None:
    """Explicit taxonomy presets are not silently backfilled; declared canonical presets keep canonical order."""
    ws = tmp_path / "ws"
    _init(ws)
    tax_path = ws / "rules" / "taxonomy.yaml"
    data = yaml.safe_load(tax_path.read_text(encoding="utf-8"))
    # Declare only ops/req in reversed order without silent backfill of dev/test.
    data["tag_presets"] = {
        "ops": data["tag_presets"]["ops"],
        "req": data["tag_presets"]["req"],
    }
    tax_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    names = [p["name"] for p in list_tag_catalog(ws)["presets"]]
    assert names == ["req", "ops"]


def test_effective_tags_origin_precedence_and_exclusion() -> None:
    taxonomy = load_taxonomy(Path("/nonexistent"))
    meta = {
        "tags": ["role:ops", "ops:deploy"],
        "llm_tags": ["role:ops", "req:data_model"],
        "llm_tag_details": [{"tag": "req:data_model", "confidence": 0.42}],
        "curated": {"extra_tags": ["role:ops"], "excluded_tags": ["ops:deploy"]},
    }
    merged = {item["tag"]: item for item in effective_tags(meta, taxonomy, ast_tags=["role:ops", "req:acceptance"])}
    assert merged["role:ops"]["origin"] == "curated"
    assert merged["role:ops"]["confidence"] == 1.0
    assert merged["req:data_model"]["origin"] == "llm"
    assert merged["req:data_model"]["confidence"] == 0.42
    assert merged["req:acceptance"]["origin"] == "ast"
    assert "ops:deploy" not in merged


def test_rule_tags_are_deterministic() -> None:
    taxonomy = load_taxonomy(Path("/nonexistent"))
    tags = derive_rule_tags(
        title="版本部署日志",
        summary="kubectl apply 后执行回滚",
        text="使用 kubectl apply -f deploy.yaml，失败后回滚",
        entities=[],
        taxonomy=taxonomy,
    )
    assert "ops:deploy" in tags
    assert "ops:rollback" in tags


def test_load_taxonomy_no_silent_backfill_and_reports_diagnostics(tmp_path: Path) -> None:
    from kb_cli.core.config import validate_workspace_config

    ws = tmp_path / "ws"
    _init(ws)
    tax_path = ws / "rules" / "taxonomy.yaml"
    data = yaml.safe_load(tax_path.read_text(encoding="utf-8"))
    for key in ("tag_taxonomy", "tag_aliases", "tag_presets"):
        data.pop(key, None)
    for cat in data["categories"].values():
        for scn in cat["scenarios"].values():
            scn.pop("default_tags", None)
    tax_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    loaded = load_taxonomy(ws)
    assert "tag_taxonomy" not in loaded
    diagnostics = validate_workspace_config(ws)
    assert any("tag_taxonomy" in msg for msg in diagnostics)


def test_meta_applies_defaults_and_respects_exclusions(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    doc_ids = _pipeline(
        ws,
        {"spec.md": ("# 需求说明\n\n## 1. 背景\n\n联机接口与验收标准说明。\n", "product_doc/requirement_spec")},
    )
    meta = _doc_meta(ws, doc_ids[0])
    assert "tag_type" not in meta
    assert "role:req" in meta["tags"]
    assert "req:acceptance" in meta["tags"]  # derived from "验收标准"

    meta["curated"] = {"extra_tags": ["运维"], "excluded_tags": ["req:acceptance"]}
    meta["llm_tags"] = ["req:data_model"]
    meta["llm_tag_details"] = [{"tag": "req:data_model", "confidence": 0.77}]
    meta_path = next((ws / "kb" / "docs").glob(f"*/*/{doc_ids[0]}/doc.meta.json"))
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    _run(ws, "meta", "--all")
    updated = _doc_meta(ws, doc_ids[0])
    assert "req:acceptance" not in updated["tags"]
    assert updated["llm_tags"] == [{"tag": "req:data_model", "confidence": 0.77}]
    assert "llm_tag_details" not in updated
    assert updated["curated"]["extra_tags"] == ["运维"]

    # Legacy llm_tags + llm_tag_details on disk must still rebuild cleanly into index.sqlite.
    updated["llm_tags"] = ["req:data_model"]
    updated["llm_tag_details"] = [{"tag": "req:data_model", "confidence": 0.65}]
    meta_path.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
    _run(ws, "index", "--rebuild")
    from sqlalchemy import inspect as sa_inspect, select
    from kb_cli.core.db import open_index_db
    from kb_cli.core.models.index import DocTag

    conn, _ = open_index_db(ws)
    try:
        row = conn.execute(
            select(DocTag.origin, DocTag.confidence).where(
                DocTag.doc_id == doc_ids[0], DocTag.tag == "req:data_model"
            )
        ).mappings().first()
        assert row is not None
        assert row["origin"] == "llm"
        assert float(row["confidence"]) == 0.65
    finally:
        conn.close()

    # Legacy index.sqlite containing deprecated tag_type / is_curated columns must fail
    # with INDEX_REBUILD_REQUIRED on read/incremental index and upgrade cleanly via --rebuild.
    import sqlite3
    from kb_cli.core.db import index_db_file
    from kb_cli.core.envelope import KBError

    legacy_conn = sqlite3.connect(str(index_db_file(ws)))
    try:
        legacy_conn.execute("ALTER TABLE docs_meta ADD COLUMN tag_type TEXT")
        legacy_conn.execute("ALTER TABLE doc_tags ADD COLUMN is_curated INTEGER NOT NULL DEFAULT 0")
        legacy_conn.commit()
    finally:
        legacy_conn.close()

    with pytest.raises(KBError) as exc_info:
        open_index_db(ws)
    assert exc_info.value.code == "INDEX_REBUILD_REQUIRED"

    _run(ws, "index", "--rebuild")
    rebuilt_conn, _ = open_index_db(ws)
    try:
        insp = sa_inspect(rebuilt_conn.connection())
        docs_cols = {c["name"] for c in insp.get_columns("docs_meta")}
        tag_cols = {c["name"] for c in insp.get_columns("doc_tags")}
        assert "tag_type" not in docs_cols
        assert "is_curated" not in tag_cols
    finally:
        rebuilt_conn.close()


def test_index_records_multi_origin_tags_and_symbol_tags(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    code = (
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n\n"
        "@app.get('/orders')\n"
        "def list_orders():\n"
        "    return run_query('orders')\n"
    )
    doc_ids = _pipeline(ws, {"app.py": (code, "code/python")})
    _run(ws, "index", "--rebuild")

    conn = sqlite3.connect(str(ws / "kb" / "index" / "index.sqlite"))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT tag, namespace, origin FROM doc_tags WHERE doc_id = ?", (doc_ids[0],)).fetchall()
        tags = {r["tag"]: r for r in rows}
        assert tags["role:dev"]["origin"] == "rule"
        assert tags["req:interface_contract"]["origin"] == "ast"
        assert tags["req:interface_contract"]["namespace"] == "req"

        sym_rows = conn.execute("SELECT symbol_id, tag, origin FROM symbol_tags").fetchall()
        assert sym_rows, "expected symbol-level tags"
        assert all(r["origin"] == "ast" for r in sym_rows)
        assert any(r["tag"] == "req:interface_contract" for r in sym_rows)
    finally:
        conn.close()

    source_symbols = _run(ws, "browse", "--tags", "req:interface_contract", "--include-symbols")
    assert source_symbols["symbols"]
    assert all("req:interface_contract" in s["tags"] for s in source_symbols["symbols"])


def test_index_migrates_v11_sqlite(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    doc_ids = _pipeline(ws, {"conf.md": ("# 配置\n\n## 1. 环境变量\n\nDB_HOST 与 DB_PORT。\n", "other/env_vars")})

    db_path = ws / "kb" / "index" / "index.sqlite"
    db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE doc_tags (
            doc_id TEXT NOT NULL,
            tag TEXT NOT NULL,
            tag_lower TEXT NOT NULL,
            is_curated INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (doc_id, tag_lower)
        );
        INSERT INTO doc_tags (doc_id, tag, tag_lower, is_curated) VALUES ('legacy', 'role:ops', 'role:ops', 0);
        """
    )
    conn.commit()
    conn.close()

    inc = runner.invoke(app, ["--root", str(ws), "index", "--json"])
    assert inc.exit_code == 1
    assert json.loads(inc.output)["errors"][0]["code"] == "INDEX_REBUILD_REQUIRED"

    _run(ws, "index", "--rebuild")

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(doc_tags)").fetchall()}
        assert {"namespace", "origin", "confidence"} <= cols
        assert "is_curated" not in cols
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'symbol_tags'").fetchone() is not None
        assert conn.execute("SELECT COUNT(*) FROM doc_tags WHERE doc_id = ?", (doc_ids[0],)).fetchone()[0] > 0
    finally:
        conn.close()


def test_browse_tag_modes_presets_and_exclusions(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    doc_ids = _pipeline(
        ws,
        {
            "deploy.md": ("# 版本部署日志\n\n## 1. 部署\n\nkubectl apply 完成发布。\n", "release/deploy_log"),
            "req.md": ("# 需求说明\n\n## 1. 接口\n\n联机接口契约与验收标准。\n", "product_doc/requirement_spec"),
        },
    )
    ops = _run(ws, "browse", "--preset", "ops")
    assert ops["applied_tags"] == ["role:ops"]
    assert {d["doc_id"] for d in ops["docs"]} == {doc_ids[0]}

    alias = _run(ws, "browse", "--tags", "运维")
    assert alias["applied_tags"] == ["role:ops"]
    assert alias["total"] == 1

    both = _run(ws, "browse", "--tags", "role:ops,ops:deploy", "--tag-mode", "all")
    assert both["total"] == 1
    union = _run(ws, "browse", "--tags", "role:ops,role:req", "--tag-mode", "any")
    assert union["total"] == 2
    intersection = _run(ws, "browse", "--tags", "role:ops,role:req", "--tag-mode", "all")
    assert intersection["total"] == 0

    excluded = _run(ws, "browse", "--tags", "role:ops", "--exclude-tags", "ops:deploy")
    assert excluded["total"] == 0


def test_tags_cli_list_facets_and_retag(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    doc_ids = _pipeline(ws, {"deploy.md": ("# 版本部署日志\n\n## 1. 部署\n\nkubectl apply 完成发布。\n", "release/deploy_log")})

    catalog = _run(ws, "tags", "list")
    namespaces = {ns["namespace"] for ns in catalog["namespaces"]}
    assert {"role", "stage", "ops", "req", "domain", "tech", "topic"} <= namespaces
    assert any(p["name"] == "ops" for p in catalog["presets"])

    facets = _run(ws, "tags", "facets")
    assert facets["index_ready"] is True
    assert facets["generation_id"] is not None
    role_tags = [item["tag"] for item in facets["namespaces"]["role"]]
    assert "role:ops" in role_tags

    meta_path = next((ws / "kb" / "docs").glob(f"*/*/{doc_ids[0]}/doc.meta.json"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    before_rev = meta["governance"]["revision"]
    meta["tags"] = []
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    retag = _run(ws, "tags", "retag")
    assert doc_ids[0] in retag["retagged"]
    updated = json.loads(meta_path.read_text(encoding="utf-8"))
    assert "role:ops" in updated["tags"]
    assert updated["governance"]["revision"] == before_rev + 1

    (meta_path.parent / "doc.md").write_text("# 版本部署日志\n\n## 1. 部署\n\n人工修改正文。\n", encoding="utf-8")
    updated["tags"] = []
    meta_path.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
    locked = _run(ws, "tags", "retag")
    assert locked["retagged"] == []
    assert doc_ids[0] in locked["skipped_locked"]
    forced = _run(ws, "tags", "retag", "--force")
    assert doc_ids[0] in forced["retagged"]


def test_validate_flags_secret_in_tags(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    doc_ids = _pipeline(ws, {"conf.md": ("# 配置\n\n## 1. 环境变量\n\nDB_HOST=localhost\n", "other/env_vars")})
    meta_path = next((ws / "kb" / "docs").glob(f"*/*/{doc_ids[0]}/doc.meta.json"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["tags"] = ["topic:password=supersecret123"]
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    res = runner.invoke(app, ["--root", str(ws), "validate", "--json"])
    assert res.exit_code != 0
    payload = json.loads(res.output)
    rules = {v["rule"] for v in payload["data"]["violations"]}
    assert "redaction_leak" in rules


def test_normalize_tags_dedupes_case_insensitively() -> None:
    taxonomy = load_taxonomy(Path("/nonexistent"))
    assert normalize_tags(["OPS:Config", "ops:config", "运维"], taxonomy) == ["ops:config", "role:ops"]


def test_validator_normalizes_and_rejects_suggested_tags() -> None:
    from kb_cli.core.extraction.validator import collect_suggested_tags, validate_candidate

    taxonomy = load_taxonomy(Path("/nonexistent"))
    inputs = {"primary": ["line one", "line two"]}
    candidate = {
        "items": [{"kind": "open_question", "title": "t", "content": "c", "tags": ["运维"]}],
        "suggested_tags": [{"tag": "ops:config", "confidence": 0.8, "reason": "config keys"}, "需求"],
    }
    assert validate_candidate(candidate, inputs, taxonomy) == []

    tags, details = collect_suggested_tags(candidate, taxonomy)
    assert tags == ["ops:config", "role:req", "role:ops"]
    assert details[0]["tag"] == "ops:config"
    assert details[0]["confidence"] == 0.8

    bad = {"items": [{"kind": "open_question", "title": "t", "content": "c"}], "suggested_tags": ["role:unknown"]}
    errors = validate_candidate(bad, inputs, taxonomy)
    assert errors and "not an allowed value" in errors[0]

    # taxonomy stays optional for older callers/tests
    assert validate_candidate({"items": [{"kind": "open_question", "title": "t", "content": "c"}]}, inputs) == []


def test_apply_suggested_tags_respects_curated_exclusions() -> None:
    from kb_cli.core.extraction.tagging import apply_suggested_tags

    taxonomy = load_taxonomy(Path("/nonexistent"))
    meta: dict[str, Any] = {"curated": {"excluded_tags": ["ops:config"]}}
    tags, details = apply_suggested_tags(
        meta,
        {"suggested_tags": [{"tag": "ops:config", "confidence": 0.9}, "role:ops"]},
        taxonomy,
    )
    assert tags == ["role:ops"]
    assert meta["llm_tags"] == [{"tag": "role:ops"}]
    assert "llm_tag_details" not in meta

    # Candidates without tag suggestions leave previous LLM tags untouched.
    kept, _ = apply_suggested_tags(meta, {"items": [{"kind": "fact"}]}, taxonomy)
    assert kept == ["role:ops"]
    assert meta["llm_tags"] == [{"tag": "role:ops"}]


def test_extraction_snapshot_injects_tag_taxonomy(tmp_path: Path) -> None:
    from kb_cli.core.extraction.queue import submit_job

    ws = tmp_path / "ws"
    doc_ids = _pipeline(ws, {"spec.md": ("# 需求说明\n\n## 1. 接口\n\n联机接口契约说明。\n", "product_doc/requirement_spec")})
    cfg_path = ws / "kb-cli.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg.setdefault("extraction", {}).setdefault("profiles", {})["p1"] = {
        "agent": "pi",
        "model": "openai/gpt-4o-mini",
        "skills": [],
        "timeout_sec": 30,
        "max_attempts": 1,
    }
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    res = submit_job(ws, doc_id=doc_ids[0], profile_id="p1")
    assert res.get("accepted"), res
    snapshot = ws / ".kb-cli" / "extract" / res["job_id"] / "tag_taxonomy.json"
    assert snapshot.is_file()
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    assert "role" in payload["tag_taxonomy"]
    assert payload["tag_aliases"]["运维"] == "role:ops"


def test_legacy_tag_type_cleaned_by_index_rebuild_and_pipeline(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    doc_ids = _pipeline(ws, {"spec.md": ("# Spec\n\nInitial content.\n", "product_doc/tech_design")})
    meta_path = next((ws / "kb" / "docs").glob(f"*/*/{doc_ids[0]}/doc.meta.json"))
    legacy_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    legacy_meta["tag_type"] = "doc"
    meta_path.write_text(json.dumps(legacy_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # index --rebuild must strip legacy tag_type so validate passes afterwards
    _run(ws, "index", "--rebuild")
    rebuilt_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert "tag_type" not in rebuilt_meta
    val_rep = _run(ws, "validate")
    assert val_rep["passed"] is True

    # Pipeline meta must also strip legacy tag_type from untouched docs before validating
    legacy_meta["tag_type"] = "doc"
    meta_path.write_text(json.dumps(legacy_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    second = ws / "sources" / "second.md"
    second.write_text("# Second\n\nSecond doc.\n", encoding="utf-8")
    _ingest(ws, second, "product_doc/tech_design")
    _run(ws, "normalize", "--all")
    _run(ws, "meta", "--all")
    assert "tag_type" not in json.loads(meta_path.read_text(encoding="utf-8"))
