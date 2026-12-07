"""Place the standalone executable in a user command directory."""

from __future__ import annotations

import filecmp
import os
import re
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from kb_cli import __version__
from kb_cli.core.envelope import KBError
from kb_cli.core.lock import workspace_lock

_VERSION_DIR = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")


def _paths(windows: bool) -> tuple[Path, Path]:
    if windows:
        default_root = Path(os.environ["LOCALAPPDATA"]) / "kb-cli"
        root = Path(os.environ.get("KB_CLI_INSTALL_DIR", default_root)).expanduser().resolve()
        return root, root / "kb-cli.exe"
    data_dir = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    root = Path(os.environ.get("KB_CLI_INSTALL_DIR", data_dir / "kb-cli")).expanduser().resolve()
    bin_dir = Path(os.environ.get("KB_CLI_BIN_DIR", Path.home() / ".local/bin")).expanduser().resolve()
    return root, bin_dir / "kb-cli"


def standalone_launcher() -> Path | None:
    """Find the active launcher for the current standalone executable."""
    if not getattr(sys, "frozen", False):
        return None
    _, launcher = _paths(sys.platform == "win32")
    if launcher.is_file() and launcher.samefile(sys.executable):
        return launcher
    # Custom install destinations may no longer be set in the environment.
    on_path = shutil.which("kb-cli")
    if on_path and Path(on_path).samefile(sys.executable):
        return Path(on_path).absolute()
    invoked = Path(sys.argv[0]).absolute()
    if invoked.is_symlink() and invoked.samefile(sys.executable):
        return invoked
    return None


def standalone_command_path() -> Path | None:
    """Return the offline install destination when running an extracted executable."""
    if getattr(sys, "frozen", False) and standalone_launcher() is None:
        return _paths(sys.platform == "win32")[1]
    return None


def _installed_path(launcher: Path, versions: Path, windows: bool) -> Path | None:
    if not launcher.exists() and not launcher.is_symlink():
        return None
    if not windows and launcher.is_symlink():
        target = launcher.resolve()
        if target.is_relative_to(versions):
            parts = target.relative_to(versions).parts
            if len(parts) == 3 and _VERSION_DIR.fullmatch(parts[0]) and parts[1:] == ("bin", launcher.name):
                return target
    if windows and launcher.is_file() and versions.is_dir():
        for version_dir in versions.iterdir():
            candidate = version_dir / "bin" / launcher.name
            if (_VERSION_DIR.fullmatch(version_dir.name) and candidate.resolve() == candidate
                    and candidate.is_file() and launcher.samefile(candidate)):
                return candidate
    raise KBError("INSTALL_CONFLICT", f"Another installation owns {launcher}. Uninstall it first.")


def _stage_executable(source: Path, target: Path) -> None:
    if target.resolve() != target:
        raise KBError("INSTALL_CONFLICT", f"Unexpected symlink in {target}.")
    if target.exists():
        if not target.is_file() or not filecmp.cmp(source, target, shallow=False):
            raise KBError("INSTALL_CONFLICT", f"A different executable is already installed at {target}.")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".kb-cli-", dir=target.parent) as directory:
        staged = Path(directory) / target.name
        shutil.copy2(source, staged)
        staged.replace(target)


def _activate(launcher: Path, target: Path, windows: bool) -> None:
    launcher.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".kb-cli-", dir=launcher.parent) as directory:
        staged = Path(directory) / launcher.name
        if windows:
            staged.hardlink_to(target)
        else:
            staged.symlink_to(target)
        staged.replace(launcher)


def _remove_version(target: Path) -> None:
    target.unlink(missing_ok=True)
    for directory in (target.parent, target.parent.parent):
        try:
            directory.rmdir()
        except OSError:
            break


def install_standalone(*, check: bool = False, uninstall: bool = False) -> tuple[dict[str, Any], str]:
    """Inspect or manage a standalone installation using the extracted release."""
    if not getattr(sys, "frozen", False):
        raise KBError("STANDALONE_REQUIRED", "Run the installer with the extracted standalone executable.")
    if check and uninstall:
        raise KBError("INSTALL_OPTION_CONFLICT", "Choose either --check or --uninstall.")
    windows = sys.platform == "win32"
    source = Path(sys.executable).resolve()
    root, launcher = _paths(windows)
    versions = root / "versions"
    target = versions / f"v{__version__}" / "bin" / launcher.name
    if target == launcher:
        raise KBError("INSTALL_CONFLICT", "Choose a command directory outside the version directory.")
    cleanup_note = ""
    try:
        with workspace_lock(root, exclusive=not check):
            installed = _installed_path(launcher, versions, windows)
            if check:
                current = installed.parent.parent.name.removeprefix("v") if installed else None
                data = {"installed_version": current, "bundle_version": __version__, "launcher": str(launcher)}
                return data, f"Installed: {current or 'none'}\nBundle: {__version__}"
            if uninstall:
                if installed:
                    launcher.unlink()
                    _remove_version(installed)
                return {"launcher": str(launcher), "removed": installed is not None}, "kb-cli uninstalled."
            _stage_executable(source, target)
            if installed != target:
                _activate(launcher, target, windows)
                if installed:
                    try:
                        _remove_version(installed)
                    except OSError as exc:
                        cleanup_note = f"\nCould not remove the previous executable at {installed}: {exc}"
    except OSError as exc:
        raise KBError("INSTALL_FAILED", f"{exc}. Stop running kb-cli processes and retry from the extracted copy.") from exc

    text = f"Installed kb-cli {__version__}\n{launcher} -> {target}{cleanup_note}"
    active = shutil.which("kb-cli")
    if active is None or Path(active).resolve() != launcher.resolve():
        text += f"\nPut {launcher.parent} first on PATH, or run {launcher} directly."
    return {"version": __version__, "launcher": str(launcher), "executable": str(target)}, text
