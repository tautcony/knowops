"""Install, upgrade or remove a local kb-cli release."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from kb_cli.core.lock import workspace_lock

_VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
_VERSION_FILE = "bundle-version"


def _paths() -> tuple[Path, Path]:
    if sys.platform == "win32":
        default_root = Path(os.environ["LOCALAPPDATA"]) / "kb-cli"
        root = Path(os.environ.get("KB_CLI_INSTALL_DIR", default_root)).expanduser().resolve()
        return root, root / "kb-cli.cmd"
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    root = Path(os.environ.get("KB_CLI_INSTALL_DIR", data_home / "kb-cli")).expanduser().resolve()
    bin_dir = Path(os.environ.get("KB_CLI_BIN_DIR", Path.home() / ".local" / "bin")).expanduser().resolve()
    return root, bin_dir / "kb-cli"


def _version(path: Path) -> str:
    version = path.read_text(encoding="ascii").strip()
    if not _VERSION.fullmatch(version):
        raise ValueError(f"Invalid release version in {path}")
    return version


def _installed(launcher: Path, marker: str) -> str | None:
    if launcher.is_symlink():
        raise ValueError(f"Another installation owns {launcher}")
    if not launcher.exists():
        return None
    with launcher.open("rb") as stream:
        stream.readline(128)
        metadata = stream.readline(128).decode("ascii", errors="replace").strip()
    if metadata.startswith(marker):
        version = metadata.removeprefix(marker)
        if _VERSION.fullmatch(version):
            return version
    raise ValueError(f"Another installation owns {launcher}")


def _activate(launcher: Path, target: Path, marker: str, version: str) -> None:
    if sys.platform == "win32":
        release = f"%~dp0versions\\{version}"
        content = (
            f'@echo off\n{marker}{version}\n'
            f'"{release}\\python\\python.exe" -I -X utf8 "{release}\\launch_bundle.py" %*\n'
        )
    else:
        python = shlex.quote(str(target / "python" / "bin" / "python3.12"))
        launch = shlex.quote(str(target / "launch_bundle.py"))
        content = f'#!/bin/sh\n{marker}{version}\nexec {python} -I -X utf8 {launch} "$@"\n'
    launcher.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=launcher.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(content)
    try:
        tmp.chmod(0o755)
        tmp.replace(launcher)
    finally:
        tmp.unlink(missing_ok=True)


def _remove_inactive(versions: Path, active: str | None) -> bool:
    removed = True
    for old in versions.glob("*"):
        version_file = old / _VERSION_FILE
        if (old.name != active and _VERSION.fullmatch(old.name) and not old.is_symlink()
                and version_file.is_file() and version_file.read_text(encoding="ascii").strip() == old.name):
            try:
                shutil.rmtree(old)
            except OSError as exc:
                if old.is_dir() and not version_file.exists():
                    version_file.write_text(old.name + "\n", encoding="ascii")
                removed = False
                print(f"Could not remove {old}: {exc}. Close running kb-cli processes and retry.", file=sys.stderr)
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="install.ps1" if sys.platform == "win32" else "install.sh",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Environment variables\n"
            "  KB_CLI_INSTALL_DIR  Override the installation directory.\n"
            "  KB_CLI_BIN_DIR      Override the command directory on macOS and Linux.\n\n"
            "Use the same values for installation, upgrades, and uninstall."
        ),
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Show the installed and bundled versions.")
    action.add_argument("--uninstall", action="store_true", help="Remove the managed installation.")
    args = parser.parse_args()
    bundle = Path(__file__).resolve().parent
    root, launcher = _paths()
    marker_prefix = "@rem" if sys.platform == "win32" else "#"
    owner = hashlib.sha256(os.fsencode(root)).hexdigest()
    marker = f"{marker_prefix} kb-cli-offline {owner} "
    versions = root / "versions"

    with workspace_lock(root, exclusive=not args.check):
        installed = _installed(launcher, marker)
        if args.uninstall:
            launcher.unlink(missing_ok=True)
            if not _remove_inactive(versions, active=None):
                return 1
            print("kb-cli uninstalled.")
            return 0

        version = _version(bundle / _VERSION_FILE)
        if args.check:
            print(f"Installed: {installed or 'none'}\nBundle: {version}")
            return 0

        target = versions / version
        if not target.exists():
            versions.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix=".install-", dir=versions) as directory:
                prepared = Path(directory) / version
                shutil.copytree(
                    bundle, prepared, symlinks=True,
                    ignore=shutil.ignore_patterns("install.sh", "install.ps1", "install_bundle.py"),
                )
                prepared.replace(target)
        elif target.is_symlink() or _version(target / _VERSION_FILE) != version:
            raise ValueError(f"Unexpected files at {target}")
        _activate(launcher, target, marker, version)
        _remove_inactive(versions, active=version)
    print(f"Installed kb-cli {version} at {launcher}")
    active = shutil.which("kb-cli")
    if active is None or Path(active).resolve() != launcher.resolve():
        print(f"Put {launcher.parent} first on PATH, or run {launcher} directly.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        print(f"kb-cli: {error}", file=sys.stderr)
        raise SystemExit(1) from error
