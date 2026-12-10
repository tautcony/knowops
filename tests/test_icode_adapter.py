"""Tests for the iCode CLI extraction adapter (agent: icode)."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from kb_cli.core.extraction.agent_adapter import AgentExecutionError, run_agent
from kb_cli.core.extraction.icode_adapter import build_icode_cli_command

FAKE_ICODE = '''#!{python}
import json
import os
import sys

argv = sys.argv[1:]
rec = os.environ.get("FAKE_ICODE_RECORD")
if rec:
    with open(rec + ".args", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(argv))

if "--version" in argv:
    print("0.38.0")
    sys.exit(0)

if argv[:2] == ["model", "list"]:
    print(json.dumps({{"models": [
        {{"id": "156319b07d50", "name": "ds offical", "provider": "deepseek-openai",
          "modelId": "deepseek-flash", "maxContextTokens": 200000, "active": True}},
        {{"id": "d6b7a68923c8", "name": "Profile 1", "provider": "openai",
          "modelId": "deepseek-v4.1-flash-1017", "maxContextTokens": 200000, "active": False}}
    ]}}))
    sys.exit(0)

if "run" not in argv:
    print("unexpected command", file=sys.stderr)
    sys.exit(2)

if "-t" in argv:
    prompt_name = argv[argv.index("-t") + 1]
    prompt_path = os.path.join(os.getcwd(), prompt_name)
    if rec:
        with open(prompt_path, "rb") as src, open(rec + ".prompt", "wb") as dst:
            dst.write(src.read())

fail_code = os.environ.get("FAKE_ICODE_FAIL_CODE")
if fail_code:
    print(json.dumps({{"error": "Model profile not found: " + fail_code,
                       "code": fail_code}}), file=sys.stderr)
    sys.exit(1)

candidate = json.dumps({{"schema_version": "1.1", "items": [
    {{"kind": "rule", "title": "iCode rule", "content": "body", "evidences": []}}
]}})
print(json.dumps({{"session_id": "s-1", "result": "```json\\n" + candidate + "\\n```", "duration": 1.0}}))
'''


def _make_fake_icode(tmp_path: Path) -> Path:
    script = tmp_path / "fake-icode"
    script.write_text(FAKE_ICODE.format(python=sys.executable), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _make_snapshot(tmp_path: Path) -> Path:
    snap = tmp_path / "snapshot"
    (snap / "inputs").mkdir(parents=True)
    (snap / "inputs" / "manifest.json").write_text(
        json.dumps({"inputs": [{"file": "inputs/doc.md"}]}),
        encoding="utf-8",
    )
    (snap / "inputs" / "doc.md").write_text("line one\nline two\n", encoding="utf-8")
    return snap


def test_build_icode_cli_command_flag_order() -> None:
    cmd = build_icode_cli_command(
        resolved_bin="/opt/icode",
        agent_profile="Explore",
        model="156319b07d50",
        workdir="/tmp/snap",
        prompt_file="agent-prompt.txt",
    )
    assert cmd == [
        "/opt/icode",
        "run",
        "-a",
        "Explore",
        "-m",
        "156319b07d50",
        "-C",
        "/tmp/snap",
        "-t",
        "agent-prompt.txt",
        "-q",
        "--json",
    ]


def test_build_icode_cli_command_defaults() -> None:
    cmd = build_icode_cli_command(resolved_bin="/opt/icode", model="")
    assert cmd == ["/opt/icode", "run", "-a", "Code", "-q", "--json"]


def test_run_agent_icode_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _make_fake_icode(tmp_path)
    snap = _make_snapshot(tmp_path)
    record = tmp_path / "record"
    monkeypatch.setenv("FAKE_ICODE_RECORD", str(record))

    skill_dir = snap / ".agents" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("# demo\n", encoding="utf-8")

    res = run_agent(
        snapshot_dir=snap,
        model="156319b07d50",
        prompt="extract rules",
        skill_files=[skill_md],
        agent_bin=str(script),
        agent="icode",
        agent_profile="General",
    )

    assert res.candidate["items"][0]["title"] == "iCode rule"
    argv = json.loads(Path(f"{record}.args").read_text(encoding="utf-8"))
    assert argv[0] == "run"
    assert argv[argv.index("-a") + 1] == "General"
    assert argv[argv.index("-m") + 1] == "156319b07d50"
    assert Path(argv[argv.index("-C") + 1]).resolve() == snap.resolve()
    assert Path(argv[argv.index("-t") + 1]).name == "agent-prompt.txt"
    assert "--json" in argv

    prompt_text = Path(f"{record}.prompt").read_text(encoding="utf-8")
    assert f"Snapshot directory: {snap.resolve()}" in prompt_text
    assert "extract rules" in prompt_text
    assert ".agents/skills/demo/SKILL.md" in prompt_text


def test_run_agent_icode_maps_error_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _make_fake_icode(tmp_path)
    snap = _make_snapshot(tmp_path)
    monkeypatch.setenv("FAKE_ICODE_FAIL_CODE", "model_profile_not_found")

    with pytest.raises(AgentExecutionError) as excinfo:
        run_agent(
            snapshot_dir=snap,
            model="missing-model",
            prompt="extract rules",
            skill_files=[],
            agent_bin=str(script),
            agent="icode",
        )
    assert excinfo.value.code == "ICODE_MODEL_NOT_FOUND"


def test_run_agent_icode_missing_binary(tmp_path: Path) -> None:
    snap = _make_snapshot(tmp_path)
    with pytest.raises(AgentExecutionError) as excinfo:
        run_agent(
            snapshot_dir=snap,
            model="m",
            prompt="p",
            skill_files=[],
            agent_bin=str(tmp_path / "nope-icode"),
            agent="icode",
        )
    assert excinfo.value.code == "ICODE_BINARY_NOT_FOUND"


def test_run_agent_icode_repair_turn_rewrites_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _make_fake_icode(tmp_path)
    snap = _make_snapshot(tmp_path)
    record = tmp_path / "repair"
    monkeypatch.setenv("FAKE_ICODE_RECORD", str(record))

    attempts = {"n": 0}

    def _validate(candidate: dict) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ValueError("evidence quote mismatch")

    res = run_agent(
        snapshot_dir=snap,
        model="156319b07d50",
        prompt="extract rules",
        skill_files=[],
        agent_bin=str(script),
        agent="icode",
        validate_fn=_validate,
        max_repair_turns=1,
    )

    assert attempts["n"] == 2
    assert res.candidate["items"][0]["title"] == "iCode rule"
    repair_prompt = snap / "agent-prompt-repair-1.txt"
    assert repair_prompt.is_file()
    assert "Validation failed" in repair_prompt.read_text(encoding="utf-8")


def test_verify_icode_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kb_cli.core.extraction.verify import verify_extraction_profile

    script = _make_fake_icode(tmp_path)
    (tmp_path / "docs").mkdir(exist_ok=True)
    monkeypatch.delenv("FAKE_ICODE_FAIL_CODE", raising=False)

    result = verify_extraction_profile(
        tmp_path,
        profile_id="icode-cli",
        profile={
            "agent": "icode",
            "agent_bin": str(script),
            "agent_profile": "Code",
            "model": "156319b07d50",
            "skills": [],
        },
    )

    assert result["ok"] is True
    checks = result["checks"]
    assert checks["agent"]["status"] == "ok"
    assert checks["agent"]["version"] == "0.38.0"
    assert checks["model"]["status"] == "ok"
    assert checks["model"]["matched"]["id"] == "156319b07d50"
    assert "icode run" in checks["prompts"]["injection_mode"]
    assert "-t" in checks["prompts"]["command_preview"]
    assert any(m["model"] == "ds offical" for m in result["available_models"])


def test_config_validation_accepts_icode_agent(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from kb_cli.core.config import init_workspace
    from kb_cli.web.app import create_app
    from kb_cli.web.config_center import get_config_state

    ws = tmp_path / "ws"
    init_workspace(ws, release_skills=False)
    client = TestClient(create_app(ws))

    state = get_config_state(ws, "workspace")
    assert "icode" in state["options"]["agents"]

    profiles = json.loads(json.dumps((state["data"].get("extraction") or {}).get("profiles") or {}))
    profiles["icode"] = {
        "agent": "icode",
        "agent_bin": "/Users/me/Tools/icode",
        "agent_profile": "Code",
        "model": "156319b07d50",
        "skills": [],
        "prompt": "",
    }
    payload = {
        "expected_config_revision": state["config_revision"],
        "patch": {"extraction": {"profiles": profiles}},
    }
    res = client.post("/api/config/workspace/validate", json=payload)
    assert res.status_code == 200
    assert res.json()["valid"] is True

    profiles["icode"]["agent"] = "unknown"
    bad = client.post("/api/config/workspace/validate", json=payload)
    assert bad.status_code == 200
    assert bad.json()["valid"] is False
    assert any(
        e["field"] == "extraction.profiles.icode.agent" and "icode" in e["message"]
        for e in bad.json()["errors"]
    )


def test_verify_rejects_unknown_agent(tmp_path: Path) -> None:
    from kb_cli.core.extraction.verify import verify_extraction_profile

    result = verify_extraction_profile(
        tmp_path,
        profile_id="bad",
        profile={"agent": "nope", "model": "m"},
    )
    assert result["ok"] is False
    assert "不支持的 Agent 类型" in result["checks"]["agent"]["message"]


def test_icode_adapter_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _make_fake_icode(tmp_path)
    snap = _make_snapshot(tmp_path)
    monkeypatch.setenv("KB_ICODE_BIN", str(script))
    monkeypatch.setenv("FAKE_ICODE_RECORD", str(tmp_path / "env"))

    res = run_agent(
        snapshot_dir=snap,
        model="",
        prompt="p",
        skill_files=[],
        agent_bin=None,
        agent="icode",
    )
    assert res.candidate["schema_version"] == "1.1"
    argv = json.loads((tmp_path / "env.args").read_text(encoding="utf-8"))
    assert "-m" not in argv
