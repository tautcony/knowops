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
    tags, tag_type = scenario_defaults(taxonomy, "release", "deploy_log")
    assert "role:ops" in tags and tag_type == "release"
    tags, tag_type = scenario_defaults(taxonomy, "product_doc", "requirement_spec")
    assert "role:req" in tags and tag_type == "product_doc"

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


def test_preset_order_is_canonical_even_for_legacy_workspace(tmp_path: Path) -> None:
    """Old workspaces only ship ops/req; backfilled dev/test must still land in canonical order."""
    ws = tmp_path / "ws"
    _init(ws)
    tax_path = ws / "rules" / "taxonomy.yaml"
    data = yaml.safe_load(tax_path.read_text(encoding="utf-8"))
    # Simulate the pre-change contract: only ops/req, declared in the old (运维 first) order.
    data["tag_presets"] = {
        "ops": data["tag_presets"]["ops"],
        "req": data["tag_presets"]["req"],
    }
    tax_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    names = [p["name"] for p in list_tag_catalog(ws)["presets"]]
    assert names == ["req", "dev", "test", "ops"]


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


def test_load_taxonomy_backfills_old_workspace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _init(ws)
    tax_path = ws / "rules" / "taxonomy.yaml"
    data = yaml.safe_load(tax_path.read_text(encoding="utf-8"))
    for key in ("tag_taxonomy", "tag_aliases", "tag_presets"):
        data.pop(key, None)
    for cat in data["categories"].values():
        for scn in cat["scenarios"].values():
            scn.pop("default_tags", None)
            scn.pop("default_tag_type", None)
    tax_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    merged = load_taxonomy(ws)
    assert "role" in merged["tag_taxonomy"]
    assert merged["tag_aliases"]["运维"] == "role:ops"
    assert "ops" in merged["tag_presets"]
    assert "role:ops" in merged["categories"]["release"]["scenarios"]["deploy_log"]["default_tags"]


def test_meta_applies_defaults_and_respects_exclusions(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    doc_ids = _pipeline(
        ws,
        {"spec.md": ("# 需求说明\n\n## 1. 背景\n\n联机接口与验收标准说明。\n", "product_doc/requirement_spec")},
    )
    meta = _doc_meta(ws, doc_ids[0])
    assert meta["tag_type"] == "product_doc"
    assert "role:req" in meta["tags"]
    assert "req:acceptance" in meta["tags"]  # derived from "验收标准"

    meta["curated"] = {"extra_tags": ["运维"], "excluded_tags": ["req:acceptance"]}
    meta["llm_tags"] = ["req:data_model"]
    meta_path = next((ws / "kb" / "docs").glob(f"*/*/{doc_ids[0]}/doc.meta.json"))
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    _run(ws, "meta", "--all")
    updated = _doc_meta(ws, doc_ids[0])
    assert "req:acceptance" not in updated["tags"]
    assert updated["llm_tags"] == ["req:data_model"]
    assert updated["curated"]["extra_tags"] == ["运维"]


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

    _run(ws, "index")

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(doc_tags)").fetchall()}
        assert {"namespace", "origin", "confidence"} <= cols
        legacy = conn.execute("SELECT namespace, origin FROM doc_tags WHERE doc_id = 'legacy'").fetchone()
        assert legacy["namespace"] == "role"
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

    updated["governance"]["lock_human_edits"] = True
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
    assert meta["llm_tags"] == ["role:ops"]
    assert [d["tag"] for d in meta.get("llm_tag_details", [])] == []

    # Candidates without tag suggestions leave previous LLM tags untouched.
    kept, _ = apply_suggested_tags(meta, {"items": [{"kind": "fact"}]}, taxonomy)
    assert kept == ["role:ops"]
    assert meta["llm_tags"] == ["role:ops"]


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
