from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest
import tomlkit


def test_single_executable_offline_bundle(tmp_path: Path) -> None:
    archive = os.environ.get("KB_CLI_TEST_BUNDLE")
    if not archive:
        pytest.skip("set KB_CLI_TEST_BUNDLE to exercise a built release archive")
    program_dir = tmp_path / "portable application"
    if archive.endswith(".tar.gz"):
        shutil.unpack_archive(archive, program_dir, filter="data")
    else:
        shutil.unpack_archive(archive, program_dir)
    windows = sys.platform == "win32"
    executable_name = "kb-cli.exe" if windows else "kb-cli"
    installer_name = "install.ps1" if windows else "install.sh"
    assert {entry.name for entry in program_dir.iterdir()} == {executable_name, installer_name}
    executable = program_dir / executable_name
    installer = program_dir / installer_name
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "资料"
    source.mkdir()
    (source / "规则.md").write_text("# 网关需求\n\n## 限流\n\n按租户限流。\n", encoding="utf-8")

    system_path = Path(os.environ["SystemRoot"]) / "System32" if windows else tmp_path / "empty-path"
    env = os.environ | {"PATH": str(system_path), "UV_OFFLINE": "1"}

    def run(*args: str | Path) -> str:
        result = subprocess.run(
            [executable, *args], cwd=workspace, env=env, capture_output=True, encoding="utf-8", timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    help_text = run("--help")
    assert "File-First Knowledge Base CLI" in help_text
    assert "_install-binary" not in help_text
    assert "Install the extracted standalone executable" not in help_text
    version = Path(archive).name.removeprefix("kb-cli-").split("-", 1)[0]
    assert run("--version").strip() == version

    install_root = tmp_path / "installation"
    command_dir = install_root if windows else tmp_path / "command bin"
    launcher = command_dir / executable_name
    env["KB_CLI_INSTALL_DIR"] = str(install_root)
    env["KB_CLI_BIN_DIR"] = str(command_dir)
    env["PATH"] = os.pathsep.join((str(command_dir), str(system_path) if windows else "/usr/bin:/bin"))
    if windows:
        powershell = system_path / "WindowsPowerShell/v1.0/powershell.exe"
        install_command = [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", installer]
    else:
        install_command = [Path("/bin/sh"), installer]

    def manage(*args: str) -> str:
        result = subprocess.run(
            [*install_command, *args], cwd=workspace, env=env, capture_output=True, encoding="utf-8", timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    assert "Installed: none" in manage("--check")
    assert "KB_CLI_INSTALL_DIR" in manage("--help")
    manage()
    manage()
    assert f"Installed: {version}" in manage("--check")
    target = install_root / "versions" / f"v{version}" / "bin" / executable_name
    assert launcher.samefile(target)
    assert launcher.is_symlink() is (not windows)
    active = shutil.which("kb-cli", path=env["PATH"])
    assert active and Path(active).samefile(launcher)
    extracted = executable
    executable = launcher
    run("init")
    run("install", "--agent", "codex")
    connection = tomlkit.parse((workspace / ".codex" / "config.toml").read_text(encoding="utf-8"))
    connection = connection["mcp_servers"]["kb-cli"]
    assert Path(connection["command"]) == launcher
    assert (workspace / ".agents" / "skills" / "kb-search" / "SKILL.md").is_file()
    run("source", "add", "--id", "docs", "--type", "local_dir", "--path", source,
        "--category", "product_doc", "--scenario", "requirement_spec")
    run("pipeline", "run", "--source", "docs")
    assert "网关需求" in run("search", "限流")
    worker = json.loads(run("--json", "extract", "worker", "--once", "--no-tui"))
    assert worker["ok"], worker

    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def check_mcp() -> None:
        server = StdioServerParameters(
            command=connection["command"], args=connection["args"], cwd=workspace, env=env,
        )
        # Windows one-file executables pay an extra unpack plus AV-scan cost per launch,
        # so give that platform more headroom before failing the bundle check.
        budget = 180 if windows else 60
        started = time.monotonic()
        with anyio.fail_after(budget):
            async with stdio_client(server) as streams, ClientSession(*streams) as client:
                await client.initialize()
                print(f"mcp initialize: {time.monotonic() - started:.1f}s")
                result = await client.call_tool("kb_search", {"query": "限流"})
                print(f"mcp tool call: {time.monotonic() - started:.1f}s")
                assert not result.isError, result
                assert result.structuredContent is not None
                assert result.structuredContent["data"]["hits"]

    anyio.run(check_mcp)

    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port = spare.getsockname()[1]
    with subprocess.Popen(
        [executable, "web", "--port", str(port)],
        cwd=workspace, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as server:
        try:
            deadline = time.monotonic() + (60 if windows else 30)
            while time.monotonic() < deadline:
                assert server.poll() is None, f"Web server exited with code {server.returncode}"
                try:
                    with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
                        assert b"/assets/index-" in response.read()
                    break
                except (URLError, TimeoutError, HTTPException):
                    time.sleep(0.1)
            else:
                pytest.fail("Web server failed to start")
        finally:
            if windows:
                subprocess.run([system_path / "taskkill.exe", "/PID", str(server.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            else:
                server.terminate()

    manage("--uninstall")
    assert not launcher.exists() and not launcher.is_symlink()
    assert not target.exists()
    assert extracted.is_file()
    assert (workspace / "kb-cli.yaml").is_file()
    assert (workspace / "index" / "index.sqlite").is_file()
