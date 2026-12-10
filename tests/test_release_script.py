from __future__ import annotations

import os
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


RELEASE_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release.sh"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("100\tabc123\tv0.0.5\tpush", ""),
        ("101\toldsha\tv0.0.5\tpush", ""),
        ("101\tabc123\tmain\tpush", ""),
        ("101\tabc123\tv0.0.5\tworkflow_dispatch", ""),
        ("101\tabc123\tv0.0.5\tpush", "101"),
        ("", ""),
    ],
)
def test_pick_run_id_requires_new_matching_tag_push(payload: str, expected: str) -> None:
    script = RELEASE_SCRIPT.read_text(encoding="utf-8")
    pipeline = script.split("# ---------------------------------------------------------------- pipeline", 1)[1]
    pipeline = pipeline.split("# ---------------------------------------------------------------- main", 1)[0]
    result = subprocess.run(
        [
            "bash",
            "-c",
            """
WORKFLOW=ci.yml
C_YELLOW= C_OFF=
warn() { printf '%s\\n' "$*" >&2; }
gh() {
  [[ "$*" == *"--workflow=ci.yml --branch v0.0.5 --event push --limit 1"* ]] || return 2
  printf '%s\\n' "$GH_PAYLOAD"
}
""" + pipeline + '\npick_run_id abc123 v0.0.5 100',
        ],
        env=os.environ | {"GH_PAYLOAD": payload},
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout == expected


@pytest.mark.parametrize("failure", ["none", "baseline", "poll"])
def test_retag_waits_for_new_run(tmp_path: Path, failure: str) -> None:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, text=True, capture_output=True, check=True,
        ).stdout.strip()

    git("init", "--bare", str(remote))
    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "scripts").mkdir()
    (repo / "kb_cli").mkdir()
    shutil.copy(RELEASE_SCRIPT, repo / "scripts" / "release.sh")
    (repo / "kb_cli" / "__init__.py").write_text('__version__ = "0.0.5"\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "initial")
    git("remote", "add", "origin", str(remote))
    git("push", "-u", "origin", "main")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        """
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    pass
elif args[:2] == ["repo", "view"]:
    print("owner/repo")
elif args[:2] == ["run", "list"]:
    assert "--branch" in args and args[args.index("--branch") + 1] == "v0.0.5"
    assert "--event" in args and args[args.index("--event") + 1] == "push"
    assert "--limit" in args and args[args.index("--limit") + 1] == "1"
    log = Path(os.environ["GH_TEST_LOG"])
    calls = log.read_text().splitlines() if log.exists() else []
    tag = subprocess.check_output(
        ["git", "ls-remote", "--tags", "--refs", "origin", "refs/tags/v0.0.5"],
        text=True,
    ).strip()
    with log.open("a") as out:
        out.write(("pushed" if tag else "not-pushed") + "\\n")
    failure = os.environ["GH_TEST_FAILURE"]
    if (failure == "baseline" and not calls) or (failure == "poll" and len(calls) == 1):
        sys.exit(1)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    run_id = 101 if len(calls) >= 2 else 100
    print(f"{run_id}\\t{sha}\\tv0.0.5\\tpush")
elif args[:2] == ["run", "view"]:
    assert args[2] == "101", args
    if "url" in args:
        print("https://example.com/run/101")
    elif "status,conclusion" in args:
        print("completed\\tsuccess")
elif args[:2] == ["release", "view"]:
    sys.exit(1)
else:
    raise SystemExit(f"unexpected gh command: {args}")
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    for name in ("uv", "sleep"):
        command = bin_dir / name
        command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        command.chmod(0o755)

    result = subprocess.run(
        ["bash", "scripts/release.sh", "--retag", "--skip-checks", "--no-release", "--yes"],
        cwd=repo,
        env=os.environ | {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GH_TEST_LOG": str(log),
            "GH_TEST_FAILURE": failure,
        },
        text=True,
        capture_output=True,
        timeout=30,
    )
    if failure == "baseline":
        assert result.returncode != 0
        assert "无法读取 tag v0.0.5 的历史流水线" in result.stderr
        assert log.read_text().splitlines() == ["not-pushed"]
        assert not git("ls-remote", "--tags", "--refs", "origin", "refs/tags/v0.0.5")
    elif failure == "poll":
        assert result.returncode != 0
        assert "或读取流水线失败" in result.stderr
        assert log.read_text().splitlines() == ["not-pushed", "pushed"]
        assert git("ls-remote", "--tags", "--refs", "origin", "refs/tags/v0.0.5")
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert log.read_text().splitlines() == ["not-pushed", "pushed", "pushed"]
        assert "流水线 run 101" in result.stdout


@pytest.mark.parametrize("scenario", ["existing", "missing", "bad-sha", "failed", "missing-asset", "dry-run"])
def test_resume_release_uses_existing_tag_and_run(tmp_path: Path, scenario: str) -> None:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, text=True, capture_output=True, check=True,
        ).stdout.strip()

    git("init", "--bare", str(remote))
    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "scripts").mkdir()
    (repo / "kb_cli").mkdir()
    shutil.copy(RELEASE_SCRIPT, repo / "scripts" / "release.sh")
    (repo / "kb_cli" / "__init__.py").write_text('__version__ = "0.0.5"\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "release")
    git("remote", "add", "origin", str(remote))
    git("tag", "-a", "v0.0.5", "-m", "release")
    git("push", "-u", "origin", "main", "refs/tags/v0.0.5")
    tag_object = git("rev-parse", "refs/tags/v0.0.5")
    (repo / "later").write_text("later commit", encoding="utf-8")
    git("add", "later")
    git("commit", "-m", "later")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.jsonl"
    marker = tmp_path / "created"
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        """
import json
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
scenario = os.environ["GH_TEST_SCENARIO"]
with Path(os.environ["GH_TEST_LOG"]).open("a") as out:
    out.write(json.dumps(args) + "\\n")
if args[:2] == ["auth", "status"]:
    pass
elif args[:2] == ["repo", "view"]:
    print("owner/repo")
elif args[:2] == ["run", "list"]:
    assert args[args.index("--branch") + 1] == "v0.0.5"
    assert args[args.index("--event") + 1] == "push"
    revision = "HEAD" if scenario == "bad-sha" else "refs/tags/v0.0.5^{commit}"
    sha = subprocess.check_output(["git", "rev-parse", revision], text=True).strip()
    print(f"101\\t{sha}\\tv0.0.5\\tpush")
elif args[:2] == ["run", "view"]:
    assert args[2] == "101"
    if "url" in args:
        print("https://example.com/run/101")
    elif "status,conclusion" in args:
        print("completed\\tfailure" if scenario == "failed" else "completed\\tsuccess")
elif args[:2] == ["release", "view"]:
    if scenario != "existing" and not Path(os.environ["GH_TEST_MARKER"]).exists():
        sys.exit(1)
    print("https://example.com/release\\tfalse")
elif args[:2] == ["run", "download"]:
    assert args[2] == "101"
    name = args[args.index("--name") + 1]
    directory = Path(args[args.index("--dir") + 1])
    directory.mkdir(parents=True, exist_ok=True)
    if name == "dist-packages":
        files = ["kb_cli-0.0.5-py3-none-any.whl", "kb_cli-0.0.5.tar.gz"]
    else:
        target = name.removeprefix("bundle-")
        extension = "zip" if target == "windows-x64" else "tar.gz"
        files = [f"kb-cli-0.0.5-{target}.{extension}"]
    if not (scenario == "missing-asset" and name == "bundle-linux-arm64"):
        for file in files:
            (directory / file).touch()
elif args[:2] == ["release", "create"]:
    assert args[2] == "v0.0.5"
    assert all(Path(path).is_file() for path in args[5:])
    Path(os.environ["GH_TEST_MARKER"]).touch()
else:
    raise SystemExit(f"unexpected gh command: {args}")
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    args = ["bash", "scripts/release.sh", "--resume-release", "--yes"]
    if scenario == "dry-run":
        args.append("--dry-run")
    result = subprocess.run(
        args,
        cwd=repo,
        env=os.environ | {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GH_TEST_LOG": str(log),
            "GH_TEST_MARKER": str(marker),
            "GH_TEST_SCENARIO": scenario,
        },
        text=True,
        capture_output=True,
        timeout=30,
    )
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    downloads = [call for call in calls if call[:2] == ["run", "download"]]
    creates = [call for call in calls if call[:2] == ["release", "create"]]
    if scenario in ("existing", "missing", "dry-run"):
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert result.returncode != 0
    if scenario == "missing":
        assert len(downloads) == 5
        assert len(creates) == 1
        assert len(creates[0][5:]) == 6
    else:
        assert not creates
    if scenario == "missing-asset":
        assert "流水线产物缺失" in result.stderr
    if scenario == "failed":
        assert "流水线尚未成功" in result.stderr
    if scenario == "bad-sha":
        assert "没有找到 tag v0.0.5 对应提交的推送流水线" in result.stderr
    if scenario in ("existing", "bad-sha", "failed", "dry-run"):
        assert not downloads
    assert git("rev-parse", "refs/tags/v0.0.5") == tag_object
    assert git("ls-remote", "--tags", "--refs", "origin", "refs/tags/v0.0.5").split()[0] == tag_object
