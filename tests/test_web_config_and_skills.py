"""Tests for Web YAML config center, tag inventory, extraction profiles, and skills APIs."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from kb_cli.core.config import init_workspace
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.web.app import create_app


def _setup_workspace(tmp_path: Path) -> tuple[Path, str]:
    ws = tmp_path / "ws"
    init_workspace(ws)

    # Add extraction profiles to kb-cli.yaml while keeping comments
    kb_yaml = ws / "kb-cli.yaml"
    kb_yaml.write_text(
        """# Workspace config comment
version: "1.1"
web:
  port: 8765
search:
  default_status: "published"
  include_needs_review: true # keep reviewable
extraction:
  max_concurrent_jobs: 1
  profiles:
    project-knowledge:
      agent: pi
      model: "openai/gpt-4o-mini"
      startup_prompt: |
        Extract business rules.
      skills:
        - extract-project-knowledge
      timeout_sec: 1800
      max_attempts: 3
""",
        encoding="utf-8",
    )

    # Create a local_dir source with one markdown doc
    src_dir = tmp_path / "local_docs"
    src_dir.mkdir()
    (src_dir / "expense_spec.md").write_text(
        "# Expense Spec\n\n## Approval Rules\nExpenses above 5000 require VP approval.\n",
        encoding="utf-8",
    )
    add_source(
        ws,
        source_id="local-prod",
        source_type="local_dir",
        path=str(src_dir),
        category="product_doc",
        scenario="requirement_spec",
    )
    run_pipeline(ws, source_id="local-prod")

    # Find generated doc_id
    meta_files = list((ws / "docs").glob("*/*/*/doc.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    return ws, meta["doc_id"]



def test_config_center_optimistic_lock_cross_validation_and_comment_preservation(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # 1. Cross-file validation: taxonomy referencing nonexistent profile -> 400
    tax_get = client.get("/api/config/taxonomy").json()
    tax_rev = tax_get["config_revision"]
    bad_cats = json.loads(json.dumps(tax_get["data"]["categories"]))
    bad_cats["product_doc"]["scenarios"]["requirement_spec"]["extraction_profile"] = "nonexistent-profile"
    val_bad = client.post(
        "/api/config/taxonomy/validate",
        json={"expected_config_revision": tax_rev, "patch": {"categories": bad_cats}},
    ).json()
    assert val_bad["valid"] is False
    assert any("nonexistent-profile" in e["message"] for e in val_bad["errors"])

    # 2. Valid taxonomy binding + comment preservation
    tax_path = ws / "rules" / "taxonomy.yaml"
    original_tax_text = tax_path.read_text(encoding="utf-8")
    assert "# " in original_tax_text  # taxonomy.yaml has top-level comment
    good_cats = json.loads(json.dumps(tax_get["data"]["categories"]))
    good_cats["product_doc"]["scenarios"]["requirement_spec"]["extraction_profile"] = "project-knowledge"
    patch_tax = client.patch(
        "/api/config/taxonomy",
        json={"expected_config_revision": tax_rev, "patch": {"categories": good_cats}},
    )
    assert patch_tax.status_code == 200
    new_tax_text = tax_path.read_text(encoding="utf-8")
    assert "# " in new_tax_text
    assert "project-knowledge" in new_tax_text

    # 3. Workspace comment preservation & 409 optimistic lock conflict
    ws_get = client.get("/api/config/workspace").json()
    ws_rev = ws_get["config_revision"]

    patch_ws = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": ws_rev, "patch": {"web": {"port": 8899}}},
    )
    assert patch_ws.status_code == 200
    ws_text = (ws / "kb-cli.yaml").read_text(encoding="utf-8")
    assert "# Workspace config comment" in ws_text
    assert "# keep reviewable" in ws_text
    assert "8899" in ws_text

    # Stale revision -> 409 Conflict without overwriting disk
    conflict_ws = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": ws_rev, "patch": {"web": {"port": 7777}}},
    )
    assert conflict_ws.status_code == 409
    assert conflict_ws.json()["detail"]["code"] == "CONFIG_REVISION_CONFLICT"
    assert "7777" not in (ws / "kb-cli.yaml").read_text(encoding="utf-8")



def test_config_center_tag_inventory_replace_and_controlled_validation(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    tax_get = client.get("/api/config/taxonomy").json()
    rev = tax_get["config_revision"]
    tag_tax = json.loads(json.dumps(tax_get["data"]["tag_taxonomy"]))
    aliases = json.loads(json.dumps(tax_get["data"]["tag_aliases"]))
    presets = json.loads(json.dumps(tax_get["data"]["tag_presets"]))

    # 1. Controlled namespace validation rejects undeclared values in aliases, presets, and default_tags
    bad_aliases = dict(aliases, **{"bad_role": "role:nonexistent"})
    val_alias = client.post(
        "/api/config/taxonomy/validate",
        json={"expected_config_revision": rev, "patch": {"tag_aliases": bad_aliases}},
    ).json()
    assert val_alias["valid"] is False
    assert any("role:nonexistent" in e["message"] for e in val_alias["errors"])

    bad_presets = json.loads(json.dumps(presets))
    bad_presets["req"]["tags"] = ["role:nonexistent"]
    val_preset = client.post(
        "/api/config/taxonomy/validate",
        json={"expected_config_revision": rev, "patch": {"tag_presets": bad_presets}},
    ).json()
    assert val_preset["valid"] is False
    assert any("role:nonexistent" in e["message"] for e in val_preset["errors"])

    # 2. Deleting entries in tag_taxonomy / tag_aliases / tag_presets removes them from disk YAML
    tag_tax["tech"]["values"].pop("mq", None)
    aliases.pop("运维视角", None)
    presets.pop("ops", None)
    patch_res = client.patch(
        "/api/config/taxonomy",
        json={
            "expected_config_revision": rev,
            "patch": {
                "tag_taxonomy": tag_tax,
                "tag_aliases": aliases,
                "tag_presets": presets,
            },
        },
    )
    assert patch_res.status_code == 200
    reloaded = client.get("/api/config/taxonomy").json()["data"]
    assert "mq" not in reloaded["tag_taxonomy"]["tech"]["values"]
    assert "运维视角" not in reloaded["tag_aliases"]
    assert "ops" not in reloaded["tag_presets"]



def test_config_center_profile_deletion_and_source_id_validation(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # Delete profile via PATCH /api/config/workspace
    ws_get = client.get("/api/config/workspace").json()
    rev = ws_get["config_revision"]
    assert "project-knowledge" in ws_get["data"]["extraction"]["profiles"]
    patch_res = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": rev, "patch": {"extraction": {"max_concurrent_jobs": 1, "profiles": {}}}},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["data"]["extraction"]["profiles"] == {}

    # Validate sources using canonical source_id / source_type
    src_get = client.get("/api/config/sources").json()
    val_res = client.post(
        "/api/config/sources/validate",
        json={"expected_config_revision": src_get["config_revision"], "patch": {"sources": src_get["data"]["sources"]}},
    )
    assert val_res.status_code == 200
    assert val_res.json()["valid"] is True



def test_config_center_blocks_deleting_bound_profile_and_normalizes_legacy_source_fields(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # Bind project-knowledge in taxonomy
    tax_get = client.get("/api/config/taxonomy").json()
    cats = json.loads(json.dumps(tax_get["data"]["categories"]))
    cats["product_doc"]["scenarios"]["requirement_spec"]["extraction_profile"] = "project-knowledge"
    assert client.patch(
        "/api/config/taxonomy",
        json={"expected_config_revision": tax_get["config_revision"], "patch": {"categories": cats}},
    ).status_code == 200

    # Attempt to delete bound profile from workspace -> 400
    ws_get = client.get("/api/config/workspace").json()
    new_enh = json.loads(json.dumps(ws_get["data"]["extraction"]))
    new_enh["profiles"].pop("project-knowledge", None)
    del_res = client.patch(
        "/api/config/workspace",
        json={"expected_config_revision": ws_get["config_revision"], "patch": {"extraction": new_enh}},
    )
    assert del_res.status_code == 400
    errs = del_res.json()["detail"]["errors"]
    assert any("project-knowledge" in e["message"] and "product_doc/requirement_spec" in e["message"] for e in errs)

    # Legacy id/type submitted to /api/config/sources is normalized to source_id/source_type
    src_get = client.get("/api/config/sources").json()
    patch_src = client.patch(
        "/api/config/sources",
        json={
            "expected_config_revision": src_get["config_revision"],
            "data": {
                "sources": [
                    {
                        "id": "legacy-src",
                        "type": "local_dir",
                        "path": str(ws / "local_src"),
                        "path_mappings": [{"glob": "**/*.md", "doc_type": "product_doc/requirement_spec"}],
                    }
                ]
            },
        },
    )
    assert patch_src.status_code == 200
    saved_src = patch_src.json()["data"]["sources"][0]
    assert saved_src["source_id"] == "legacy-src"
    assert saved_src["source_type"] == "local_dir"
    assert "id" not in saved_src
    assert "type" not in saved_src

    sources_list = client.get("/api/sources")
    assert sources_list.status_code == 200
    assert sources_list.json()["sources"][0]["source_id"] == "legacy-src"



def test_default_config_excludes_llm(tmp_path: Path) -> None:
    from kb_cli.core.config import DEFAULT_KB_CLI_YAML, load_config

    assert "llm:" not in DEFAULT_KB_CLI_YAML
    ws, _ = _setup_workspace(tmp_path)
    cfg = load_config(ws)
    assert "llm" not in cfg
    client = TestClient(create_app(ws))
    ws_cfg = client.get("/api/config/workspace")
    assert ws_cfg.status_code == 200
    assert "llm" not in ws_cfg.json()["data"]
    assert "llm" not in ws_cfg.json()["effective_scope"]



def test_extraction_profile_verify_endpoint_and_extended_fields(tmp_path: Path) -> None:
    from kb_cli.core.extraction.profiles import resolve_profile, snapshot_profile_to_dir

    ws, _ = _setup_workspace(tmp_path)
    # Create a workspace skill so skill loading check resolves it
    skill_dir = ws / "skills" / "extraction" / "extract-project-knowledge"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: extract-project-knowledge\n---\n# Extract\n", encoding="utf-8")

    # Create a mock pi executable supporting --version, --list-models, and -p
    mock_pi = tmp_path / "mock-pi"
    mock_pi.write_text(
        """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
if "--version" in args:
    print("1.7.0")
    sys.exit(0)
if "--list-models" in args:
    print("provider  model            context  max-out  thinking  images")
    print("deepseek  deepseek-flash   1M       384K     yes       yes")
    sys.exit(0)
print('{"ok": true}')
""",
        encoding="utf-8",
    )
    mock_pi.chmod(0o755)

    client = TestClient(create_app(ws))

    # 1. Valid profile with mock pi
    ok_res = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "project-knowledge",
            "profile": {
                "agent": "pi",
                "agent_bin": str(mock_pi),
                "provider": "deepseek",
                "model": "deepseek-flash",
                "thinking": "medium",
                "tools": "read,write",
                "system_prompt": "Always output strict JSON.",
                "prompt": "Extract facts carefully.",
                "skills": ["extract-project-knowledge"],
                "timeout_sec": 300,
                "max_attempts": 2,
                "max_concurrency": 2,
            },
        },
    )
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert body["ok"] is True
    assert body["checks"]["agent"]["status"] == "ok"
    assert body["checks"]["agent"]["version"] == "1.7.0"
    assert body["checks"]["model"]["status"] == "ok"
    assert body["checks"]["skills"]["status"] == "ok"
    assert body["checks"]["skills"]["loaded"][0]["source"] == "workspace"
    assert body["checks"]["prompts"]["system_prompt_injected"] is True
    assert "--append-system-prompt" in body["checks"]["prompts"]["command_preview"]
    assert "--provider deepseek" in body["checks"]["prompts"]["command_preview"]
    assert "--thinking medium" in body["checks"]["prompts"]["command_preview"]
    assert "--tools read,write" in body["checks"]["prompts"]["command_preview"]

    # 2. Missing agent binary and missing skill report errors cleanly
    bad_res = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "broken",
            "profile": {
                "agent": "pi",
                "agent_bin": str(tmp_path / "nonexistent-pi"),
                "model": "deepseek-flash",
                "skills": ["missing-skill-xyz"],
            },
        },
    )
    assert bad_res.status_code == 200
    bad_body = bad_res.json()
    assert bad_body["ok"] is False
    assert bad_body["checks"]["agent"]["status"] == "error"
    assert bad_body["checks"]["skills"]["status"] == "error"

    # 3. Verify resolve_profile & snapshot_profile_to_dir persist extended fields
    kb_yaml = ws / "kb-cli.yaml"
    kb_yaml.write_text(
        kb_yaml.read_text(encoding="utf-8")
        + "\n      provider: deepseek\n      thinking: low\n      tools: read\n      system_prompt: Strict mode\n      agent_bin: "
        + str(mock_pi)
        + "\n",
        encoding="utf-8",
    )
    resolved = resolve_profile(ws, category="product_doc", scenario="requirement_spec", explicit_profile="project-knowledge")
    assert resolved is not None
    assert resolved.provider == "deepseek"
    assert resolved.thinking == "low"
    assert resolved.tools == "read"
    assert resolved.system_prompt == "Strict mode"
    assert resolved.agent_bin == str(mock_pi)
    snap_dir = tmp_path / "snap"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snapshot_profile_to_dir(resolved, snap_dir)
    snapped_meta = json.loads((snap_dir / "profile.json").read_text(encoding="utf-8"))
    assert snapped_meta["provider"] == "deepseek"
    assert snapped_meta["system_prompt"] == "Strict mode"
    assert snapped_meta["agent_bin"] == str(mock_pi)
    assert (snap_dir / ".agents" / "skills" / "extract-project-knowledge" / "SKILL.md").is_file()

    # 4. Verify ACP mode inlines skill contents and lists set_config_option in command preview
    acp_verify = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "acp-prof",
            "profile": {
                "agent": "acp",
                "agent_bin": str(mock_pi),
                "model": "deepseek-flash",
                "system_prompt": "ACP sys",
                "skills": ["extract-project-knowledge"],
            },
        },
    )
    assert acp_verify.status_code == 200
    acp_body = acp_verify.json()
    assert acp_body["ok"] is True
    assert "<skill path=" in acp_body["checks"]["prompts"]["rendered_prompt_preview"]
    assert "name: extract-project-knowledge" in acp_body["checks"]["prompts"]["rendered_prompt_preview"]
    assert "session/set_config_option" in acp_body["checks"]["prompts"]["command_preview"]

    # 5. Verify multi-token npx-style agent_bin command resolution with leading ENV=VAL
    npx_like_verify = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "acp-npx",
            "profile": {
                "agent": "acp",
                "agent_bin": f"CODEX_PATH=/usr/local/bin/codex python3 -u {mock_pi}",
                "model": "gpt-5",
                "skills": ["extract-project-knowledge"],
            },
        },
    )
    assert npx_like_verify.status_code == 200
    npx_body = npx_like_verify.json()
    assert npx_body["ok"] is True
    assert npx_body["checks"]["agent"]["status"] == "ok"
    assert npx_body["checks"]["agent"]["env"] == {"CODEX_PATH": "/usr/local/bin/codex"}
    assert npx_body["checks"]["agent"]["command"][0] == "python3"
    assert npx_body["checks"]["agent"]["command"][1:] == ["-u", str(mock_pi)]

    # 6. Verify ACP model list discovery from configOptions and models.availableModels (strict init-before-session/new)
    mock_acp = tmp_path / "mock-acp.py"
    mock_acp.write_text(
        """#!/usr/bin/env python3
import json, sys
from pathlib import Path

initialized = False
for line in sys.stdin:
    req = json.loads(line)
    rid = req.get("id")
    if req.get("method") == "initialize":
        initialized = True
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif req.get("method") == "session/new":
        assert Path(req["params"]["cwd"]) == Path.cwd()
        assert (Path.cwd() / "kb-cli.yaml").is_file()
        if not initialized:
            print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "not initialized"}}), flush=True)
            break
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": "s1",
                "configOptions": [{
                    "id": "model",
                    "category": "model",
                    "options": [
                        {"value": "deepseek/deepseek-flash", "name": "deepseek-flash"},
                        {
                            "group": "deepseek-official",
                            "name": "DeepSeek",
                            "options": [
                                {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                            ],
                        },
                    ],
                }],
                "models": {
                    "availableModels": [
                        {"modelId": "gpt-6.2-sol[medium]", "name": "6.2 Sol (medium)"},
                    ],
                },
            },
        }), flush=True)
        break
""",
        encoding="utf-8",
    )
    mock_acp.chmod(0o755)
    acp_models_res = client.post(
        "/api/config/extraction/verify",
        json={
            "profile_id": "acp-models",
            "profile": {
                "agent": "acp",
                "agent_bin": f"python3 -u {mock_acp}",
                "model": "deepseek-flash",
                "skills": ["extract-project-knowledge"],
            },
        },
    )
    assert acp_models_res.status_code == 200
    acp_models_body = acp_models_res.json()
    assert acp_models_body["ok"] is True
    assert acp_models_body["checks"]["model"]["status"] == "ok"
    assert len(acp_models_body["available_models"]) == 3
    assert acp_models_body["available_models"][0]["provider"] == "deepseek"
    assert acp_models_body["available_models"][0]["model"] == "deepseek-flash"
    assert acp_models_body["available_models"][1]["provider"] == "deepseek-official"
    assert acp_models_body["available_models"][1]["model"] == "deepseek-v4-pro"
    assert acp_models_body["available_models"][2]["provider"] == ""
    assert acp_models_body["available_models"][2]["model"] == "gpt-6.2-sol[medium]"



def test_extraction_skills_crud_and_inherited_readonly(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    proj_skill = ws / ".agents" / "skills" / "proj-domain-guide"
    proj_skill.mkdir(parents=True, exist_ok=True)
    (proj_skill / "SKILL.md").write_text(
        "---\nname: proj-domain-guide\ndescription: Inherited project skill\n---\n\n# Guide\n",
        encoding="utf-8",
    )

    client = TestClient(create_app(ws))
    lst = client.get("/api/extraction/skills")
    assert lst.status_code == 200
    by_id = {s["skill_id"]: s for s in lst.json()["skills"]}
    assert "extract-project-knowledge" in by_id
    assert by_id["extract-project-knowledge"]["editable"] is False
    assert by_id["proj-domain-guide"]["editable"] is False
    assert by_id["proj-domain-guide"]["origin"] == "project"

    # Editing or deleting inherited skill -> 403
    assert client.put("/api/extraction/skills/proj-domain-guide", json={"content": "hack"}).status_code == 403
    assert client.delete("/api/extraction/skills/proj-domain-guide").status_code == 403

    # Creating, updating, and deleting workspace skill -> 200
    create_res = client.put(
        "/api/extraction/skills/product-custom-rule",
        json={"content": "---\nname: product-custom-rule\ndescription: Custom rule\n---\n\n# Rule v1\n"},
    )
    assert create_res.status_code == 200
    assert create_res.json()["skill"]["editable"] is True
    assert create_res.json()["skill"]["origin"] == "workspace"

    del_res = client.delete("/api/extraction/skills/product-custom-rule")
    assert del_res.status_code == 200
    assert not (ws / "skills" / "extraction" / "product-custom-rule").exists()

