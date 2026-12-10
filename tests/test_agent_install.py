from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import tomlkit
import yaml
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from typer.testing import CliRunner

from kb_cli import cli
from kb_cli.core import agent_install_tui, agent_profiles
from kb_cli.core.agent_install import install_project_agents
from kb_cli.core.envelope import KBError

runner = CliRunner()
pytest.importorskip("mcp")


def test_install_merges_agent_configs_and_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "工程 with spaces"
    project.mkdir()
    kb_dir = tmp_path / "my-custom-kb"
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    codex = project / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('# Existing comment\nmodel = "existing"\n[mcp_servers.other]\ncommand = "other"\n', encoding="utf-8")
    pi = project / ".pi" / "mcp.json"
    pi.parent.mkdir()
    pi.write_text('{"mcpServers":{"other":{"command":"other"}}}', encoding="utf-8")
    agents_md = project / "AGENTS.md"
    instructions = "# My project instructions\n\nMarkers: `<!-- KB-CLI:START -->` and `<!-- KB-CLI:END -->`."
    agents_md.write_text(instructions + "\n", encoding="utf-8")
    arguments = ["install", "--root", str(project), "--kb", str(kb_dir), "--agent", "codex", "--agent", "pi", "--agent", "icode", "--json"]

    result = runner.invoke(cli.app, arguments)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert data["initialized"]
    assert data["kb_root"] == str(kb_dir.resolve())
    assert (kb_dir / ".git").is_dir()
    assert not (project / "kb-cli.yaml").exists()
    connection = {"command": sys.executable, "args": ["-m", "kb_cli.cli", "--root", str(kb_dir.resolve()), "mcp"]}
    codex_text = codex.read_text(encoding="utf-8")
    assert codex_text.startswith("# Existing comment\n")
    codex_config = tomlkit.parse(codex_text).unwrap()
    assert codex_config["model"] == "existing"
    assert codex_config["mcp_servers"] == {"other": {"command": "other"}, "kb-cli": connection}
    assert json.loads(pi.read_text(encoding="utf-8"))["mcpServers"] == {
        "other": {"command": "other"}, "kb-cli": {**connection, "exposure": "direct"},
    }
    profile_path = project / data["agents"]["icode"]["config"]
    profile = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    assert profile["tools"]["mcp"] == [{"name": "kb-cli", "transport": "stdio", **connection}]
    assert profile["skills"]["paths"] == [str(project.resolve() / ".agents" / "skills")]
    assert not (tmp_path / "home").exists()
    skill = project / ".agents" / "skills" / "kb-search" / "SKILL.md"
    assert skill.is_file()
    skill.write_text("# Customized query skill\n", encoding="utf-8")

    result = runner.invoke(cli.app, arguments)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert not data["initialized"]
    assert not any(integration["changed"] for integration in data["agents"].values())
    assert agents_md.read_text(encoding="utf-8").startswith(instructions + "\n")
    assert agents_md.read_text(encoding="utf-8").splitlines().count("<!-- KB-CLI:START -->") == 1
    assert skill.read_text(encoding="utf-8") == "# Customized query skill\n"


def test_install_rejects_invalid_agent_config_before_installing(tmp_path: Path) -> None:
    pi = tmp_path / ".pi" / "mcp.json"
    pi.parent.mkdir()
    pi.write_text('{"mcpServers":[]}', encoding="utf-8")

    result = runner.invoke(cli.app, ["install", "--root", str(tmp_path), "--agent", "codex", "--agent", "pi", "--json"])
    assert result.exit_code != 0
    assert json.loads(result.output)["errors"][0]["code"] == "INVALID_AGENT_CONFIG"
    assert not (tmp_path / ".codex").exists()
    assert not (tmp_path / "kb-cli.yaml").exists()
    assert not (tmp_path / ".agents").exists()


def test_install_requires_selection_in_automation(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["install", "--root", str(tmp_path), "--json"])
    assert result.exit_code != 0
    assert json.loads(result.output)["errors"][0]["code"] == "AGENT_SELECTION_REQUIRED"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("keys", "expected"),
    [("\r", ["pi"]), ("\x1b[B \x1b[B \r", ["icode"]), ("\x03", None)],
)
def test_terminal_agent_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys: str, expected: list[str] | None,
) -> None:
    monkeypatch.setattr(agent_profiles.AgentProfile, "detected", lambda self, agent_id: agent_id == "pi")
    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        terminal.send_text(keys)
        assert agent_install_tui.select_agents(Console()) == expected


def test_install_reports_failed_step_and_stops(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".pi").mkdir()
    (tmp_path / ".pi" / "mcp.json").write_text("{", encoding="utf-8")
    progress = agent_install_tui.InstallProgress(total=4)

    with pytest.raises(KBError, match="Cannot update"):
        install_project_agents(tmp_path, ["pi"], progress_step=progress.step)
    output = capsys.readouterr().out
    assert "×  [1/4] Check project and Agent configuration" in output
    assert "[2/4]" not in output
    assert not (tmp_path / ".agents").exists()


def test_standard_profile_only_needs_a_registry_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profiles = {
        **agent_profiles.AGENT_PROFILES,
        "registered": agent_profiles.AgentProfile("Registered", ".registered/mcp.json"),
    }
    monkeypatch.setattr(agent_profiles, "AGENT_PROFILES", profiles)
    monkeypatch.setattr(agent_profiles.AgentProfile, "detected", lambda self, agent_id: agent_id == "registered")

    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        terminal.send_text("\r")
        assert agent_install_tui.select_agents(Console()) == ["registered"]

    result = runner.invoke(cli.app, ["install", "--root", str(tmp_path), "--agent", "registered", "--json"])
    assert result.exit_code == 0, result.output
    config = json.loads((tmp_path / ".registered" / "mcp.json").read_text(encoding="utf-8"))
    assert config["mcpServers"]["kb-cli"]["args"][-2:] == ["mcp", "--from-cwd"]


def test_unknown_agent_fails_before_writes(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["install", "--root", str(tmp_path), "--agent", "unknown", "--json"])
    assert result.exit_code != 0
    assert json.loads(result.output)["errors"][0]["code"] == "INVALID_AGENT"
    assert not list(tmp_path.iterdir())


def test_global_install_configures_user_files_and_uses_host_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    project = tmp_path / "project"
    other_project = tmp_path / "other project"
    home = tmp_path / "home"
    project.mkdir()
    other_project.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CODEX_HOME", str(home / "custom-codex"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(home / "custom-pi"))
    monkeypatch.setenv("APPDATA", str(home / "roaming"))

    result = runner.invoke(cli.app, ["install", "--scope", "global", "--root", str(project),
                                     "--agent", "codex", "--agent", "pi", "--agent", "icode", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert data["scope"] == "global"
    assert not list(project.iterdir())
    assert (home / ".agents/skills/kb-browse/SKILL.md").is_file()
    codex = tomlkit.parse((home / "custom-codex/config.toml").read_text(encoding="utf-8")).unwrap()
    command = codex["mcp_servers"]["kb-cli"]
    assert command["args"][-2:] == ["mcp", "--from-cwd"]
    pi = json.loads((home / "custom-pi/mcp.json").read_text(encoding="utf-8"))
    assert pi["mcpServers"]["kb-cli"] == {**command, "exposure": "direct"}
    profile = yaml.safe_load(Path(data["agents"]["icode"]["config"]).read_text(encoding="utf-8"))
    assert profile["tools"]["mcp"][0]["args"] == command["args"]
    assert "profile_directory" not in data["agents"]["icode"]
    assert runner.invoke(cli.app, ["init", "--dir", str(other_project)]).exit_code == 0

    async def call_source_status(workdir: Path):
        server = StdioServerParameters(command=command["command"], args=command["args"], cwd=workdir)
        with anyio.fail_after(15):
            async with stdio_client(server) as streams, ClientSession(*streams) as client:
                await client.initialize()
                return await client.call_tool("kb_source_status", {})

    assert not anyio.run(call_source_status, other_project).isError
    missing = anyio.run(call_source_status, project)
    assert missing.isError
    assert missing.structuredContent["errors"][0]["code"] == "WORKSPACE_NOT_INITIALIZED"


def test_wizard_cancels_scope_before_placing_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = tmp_path / "bin" / "kb-cli"
    monkeypatch.setattr(agent_install_tui, "standalone_command_path", lambda: destination)
    answers = iter([["codex"], ["yes"], None])
    monkeypatch.setattr(agent_install_tui, "choose", lambda *args, **kwargs: next(answers))
    assert agent_install_tui.run_install_wizard(tmp_path, None, None, None) is None
    assert not list(tmp_path.iterdir())
