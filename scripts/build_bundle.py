"""Build a relocatable offline release for the current platform."""

from __future__ import annotations

import argparse
import hashlib
import platform
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlretrieve
from zipfile import ZipFile

_REPO = Path(__file__).resolve().parents[1]
_RIPGREP_VERSION = "15.1.0"
_TARGETS = {
    ("Darwin", "arm64"): ("macos-arm64", "aarch64-apple-darwin"),
    ("Darwin", "x86_64"): ("macos-x64", "x86_64-apple-darwin"),
    ("Linux", "aarch64"): ("linux-arm64", "aarch64-unknown-linux-gnu"),
    ("Linux", "x86_64"): ("linux-x64", "x86_64-unknown-linux-musl"),
    ("Windows", "amd64"): ("windows-x64", "x86_64-pc-windows-msvc"),
}


def _copy_ripgrep(target: str, bundle: Path, scratch: Path) -> None:
    windows = sys.platform == "win32"
    suffix = "zip" if windows else "tar.gz"
    basename = f"ripgrep-{_RIPGREP_VERSION}-{target}"
    name = f"{basename}.{suffix}"
    base_url = f"https://github.com/BurntSushi/ripgrep/releases/download/{_RIPGREP_VERSION}"
    archive = scratch / name
    digest_file = scratch / f"{name}.sha256"
    urlretrieve(f"{base_url}/{name}", archive)
    urlretrieve(f"{base_url}/{name}.sha256", digest_file)
    digest_match = re.search(r"\b([0-9a-fA-F]{64})\b", digest_file.read_text(encoding="ascii"))
    if digest_match is None or hashlib.sha256(archive.read_bytes()).hexdigest().lower() != digest_match.group(1).lower():
        raise ValueError(f"Checksum mismatch for {name}")

    binary = "rg.exe" if windows else "rg"
    bin_dir = bundle / "bin"
    bin_dir.mkdir()
    notices = bundle / "licenses" / "ripgrep"
    notices.mkdir(parents=True)
    files = {binary: bin_dir / binary, "COPYING": notices / "COPYING", "LICENSE-MIT": notices / "LICENSE-MIT",
             "UNLICENSE": notices / "UNLICENSE"}
    if windows:
        with ZipFile(archive) as release:
            for source, dest in files.items():
                dest.write_bytes(release.read(f"{basename}/{source}"))
    else:
        with tarfile.open(archive) as release:
            for source, dest in files.items():
                stream = release.extractfile(f"{basename}/{source}")
                if stream is None:
                    raise ValueError(f"Missing {source} in {name}")
                with stream, dest.open("wb") as output:
                    shutil.copyfileobj(stream, output)
        (bin_dir / binary).chmod(0o755)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, default=Path("bundles"))
    args = parser.parse_args()
    wheel = args.wheel.resolve(strict=True)
    match = re.fullmatch(r"kb_cli-(\d+\.\d+\.\d+)-py3-none-any\.whl", wheel.name)
    if not match:
        parser.error("Expected a stable kb-cli wheel named kb_cli-X.Y.Z-py3-none-any.whl")
    version = match[1]
    machine = platform.machine().lower()
    target = _TARGETS.get((platform.system(), machine))
    if target is None:
        parser.error(f"Unsupported build host: {platform.system()} {machine}")
    platform_name, rg_target = target
    windows = sys.platform == "win32"
    name = f"kb-cli-{version}-{platform_name}"
    out = args.out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix="kb-cli-build-") as directory:
        scratch = Path(directory)
        bundle = scratch / name
        bundle.mkdir()
        runtimes = scratch / "runtimes"
        subprocess.run(
            ["uv", "python", "install", "3.12", "--install-dir", str(runtimes), "--no-bin", "--no-registry"],
            check=True,
        )
        runtime, = (path for path in runtimes.iterdir() if re.match(r"cpython-3\.12\.\d+-", path.name))
        python_root = bundle / "python"
        runtime.rename(python_root)
        python = python_root / ("python.exe" if windows else "bin/python3.12")

        requirements = scratch / "requirements.txt"
        subprocess.run(
            ["uv", "export", "--locked", "--no-dev", "--no-emit-project", "--extra", "mcp",
             "--output-file", str(requirements), "--quiet"],
            cwd=_REPO, check=True,
        )
        installer = [
            "uv", "pip", "install", "--python", str(python), "--break-system-packages",
            "--no-build", "--no-deps", "--link-mode", "copy",
        ]
        subprocess.run([*installer, "--require-hashes", "-r", str(requirements)], check=True)
        subprocess.run([*installer, str(wheel)], check=True)

        _copy_ripgrep(rg_target, bundle, scratch)
        for filename in ("launch_bundle.py", "install_bundle.py"):
            shutil.copy2(_REPO / "scripts" / filename, bundle / filename)
        install_script = "install.ps1" if windows else "install.sh"
        shutil.copy2(_REPO / install_script, bundle / install_script)
        (bundle / "bundle-version").write_text(version + "\n", encoding="ascii")
        (bundle / "bundle-platform").write_text(platform_name + "\n", encoding="ascii")
        print(shutil.make_archive(str(out / name), "zip" if windows else "gztar", scratch, name))


if __name__ == "__main__":
    main()
