from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest


def test_offline_bundle_lifecycle(tmp_path: Path) -> None:
    archive = os.environ.get("KB_CLI_TEST_BUNDLE")
    if not archive:
        pytest.skip("set KB_CLI_TEST_BUNDLE to exercise a built release archive")
    unpacked = tmp_path / "unpacked"
    if archive.endswith(".tar.gz"):
        shutil.unpack_archive(archive, unpacked, filter="data")
    else:
        shutil.unpack_archive(archive, unpacked)
    bundle, = unpacked.iterdir()
    install_root = tmp_path / "installed application"
    bin_dir = tmp_path / "command bin"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "资料"
    source.mkdir()
    (source / "规则.md").write_text("# 网关需求\n\n## 限流\n\n按租户限流。\n", encoding="utf-8")

    windows = sys.platform == "win32"
    if windows:
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        install = [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(bundle / "install.ps1")]
        launcher = install_root / "kb-cli.cmd"
        system_path = str(Path(os.environ["SystemRoot"]) / "System32")
    else:
        install = ["/bin/sh", str(bundle / "install.sh")]
        launcher = bin_dir / "kb-cli"
        system_path = "/usr/bin:/bin"
    check, uninstall = "--check", "--uninstall"
    env = os.environ | {
        "PATH": system_path,
        "KB_CLI_INSTALL_DIR": str(install_root),
        "KB_CLI_BIN_DIR": str(bin_dir),
        "UV_OFFLINE": "1",
    }

    def run(*command: str | Path, expected_code: int = 0) -> str:
        result = subprocess.run(command, cwd=workspace, env=env, capture_output=True, encoding="utf-8", timeout=60)
        assert result.returncode == expected_code, result.stdout + result.stderr
        return result.stdout

    help_text = run(*install, "--help")
    assert check in help_text and uninstall in help_text
    assert "KB_CLI_INSTALL_DIR" in help_text
    assert "KB_CLI_BIN_DIR" in help_text
    assert "on macOS and Linux" in help_text
    run(*install, "--invalid-option", expected_code=2)
    run(*install, check, uninstall, expected_code=2)
    assert "Installed: none" in run(*install, check)
    run(*install)
    assert "File-First Knowledge Base CLI" in run(launcher, "--help")
    run(launcher, "init")
    run(launcher, "source", "add", "--id", "docs", "--type", "local_dir", "--path", source,
        "--category", "product_doc", "--scenario", "requirement_spec")
    run(launcher, "pipeline", "run", "--source", "docs")
    assert "网关需求" in run(launcher, "search", "限流")

    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port = spare.getsockname()[1]
    with subprocess.Popen(
        [launcher, "web", "--port", str(port)],
        cwd=workspace, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as server:
        try:
            for _ in range(100):
                assert server.poll() is None, f"Web server exited with code {server.returncode}"
                try:
                    with urlopen(f"http://127.0.0.1:{port}/", timeout=1) as response:
                        assert b"/assets/index-" in response.read()
                    break
                except URLError:
                    time.sleep(0.1)
            else:
                pytest.fail("Web server failed to start")
        finally:
            if windows:
                subprocess.run([Path(system_path) / "taskkill.exe", "/PID", str(server.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            else:
                server.terminate()

    version_file = bundle / "bundle-version"
    original_version = version_file.read_text(encoding="ascii").strip()
    assert f"Installed: {original_version}" in run(*install, check)
    upgrade_version = f"{int(original_version.split('.')[0]) + 1}.0.0"
    version_file.write_text(upgrade_version + "\n", encoding="ascii")
    run(*install)
    assert f"Installed: {upgrade_version}" in run(*install, check)
    assert not (install_root / "versions" / original_version).exists()
    assert "File-First Knowledge Base CLI" in run(launcher, "--help")
    run(*install, uninstall)
    assert "Installed: none" in run(*install, check)
    assert not launcher.exists()
    assert (workspace / "kb-cli.yaml").is_file()
    assert (workspace / "kb" / "index" / "index.sqlite").is_file()
