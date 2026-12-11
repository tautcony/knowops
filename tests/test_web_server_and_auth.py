"""Tests for local Web server binding, SPA serving, token auth, and frontend security."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kb_cli.cli import app as cli_app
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



def test_spa_serving_and_health_without_auth(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    static_dir = tmp_path / "static"
    app = create_app(ws, static_dir=static_dir)
    client = TestClient(app)

    # Health endpoint works without any auth header
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["workspace_root"] == str(ws.resolve())

    # Unknown API route returns 404 JSON
    resp_404 = client.get("/api/nonexistent")
    assert resp_404.status_code == 404

    # A source checkout can serve the API before the frontend is built.
    assert "npm --prefix web run dev" in client.get("/").json()["message"]
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)
    index_html = '<div id="app"></div><script type="module" src="/assets/app.js"></script>'
    (static_dir / "index.html").write_text(index_html, encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('kb-cli')", encoding="utf-8")

    # SPA routes serve index.html
    for spa_route in ("/", "/sources", "/catalog", "/quality", "/jobs", "/config"):
        r = client.get(spa_route)
        assert r.status_code == 200
        assert r.text == index_html
        assert r.headers["cross-origin-opener-policy"] == "same-origin"
        assert r.headers["cross-origin-embedder-policy"] == "credentialless"

    asset = client.get("/assets/app.js")
    assert asset.text == "console.log('kb-cli')"
    assert asset.headers["cross-origin-embedder-policy"] == "credentialless"



def test_cli_web_binds_loopback_and_reads_config_port(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    runner = CliRunner()
    with patch("uvicorn.run") as mock_run:
        res = runner.invoke(cli_app, ["--root", str(ws), "web"])
        assert res.exit_code == 0, res.output
        mock_run.assert_called_once()
        _, kwargs = mock_run.call_args
        assert kwargs["host"] == "127.0.0.1"
        assert kwargs["port"] == 8765

    with patch("uvicorn.run") as mock_run:
        res2 = runner.invoke(cli_app, ["--root", str(ws), "web", "--port", "9001"])
        assert res2.exit_code == 0, res2.output
        _, kwargs2 = mock_run.call_args
        assert kwargs2["host"] == "127.0.0.1"
        assert kwargs2["port"] == 9001



def test_web_token_gate_and_spa_token_injection(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")

    client = TestClient(create_app(ws, static_dir=static_dir, auth_token="s3cret"))
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/catalog").status_code == 401
    assert client.get("/api/catalog", headers={"X-KB-Token": "nope"}).status_code == 401
    assert client.get("/api/catalog", headers={"X-KB-Token": "s3cret"}).status_code == 200
    assert client.get("/api/catalog", headers={"Authorization": "Bearer s3cret"}).status_code == 200

    # The served UI receives the token so its same-origin fetch calls can authenticate.
    page = client.get("/")
    assert page.status_code == 200
    assert '"s3cret"' in page.text
    assert "__KB_TOKEN__" in page.text
    assert "cross-origin-opener-policy" not in page.headers
    assert "cross-origin-embedder-policy" not in page.headers



def test_web_refuses_non_loopback_bind_without_token(tmp_path: Path) -> None:
    ws, _ = _setup_workspace(tmp_path)
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--root", str(ws), "web", "--host", "0.0.0.0"])
    assert res.exit_code == 2
    assert "AUTH_TOKEN_REQUIRED" in res.output or "access token" in res.output.lower()

    with patch("uvicorn.run") as mock_run:
        res2 = runner.invoke(cli_app, ["--root", str(ws), "web", "--host", "0.0.0.0", "--token", "t0k"])
        assert res2.exit_code == 0, res2.output
        app_instance = mock_run.call_args.args[0]
        assert app_instance.state.auth_token == "t0k"



def test_frontend_xss_sanitization_and_mermaid_strict_config() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    md_util = (repo_root / "web" / "src" / "utils" / "markdown.ts").read_text(encoding="utf-8")
    md_comp = (repo_root / "web" / "src" / "components" / "MarkdownPreview.vue").read_text(encoding="utf-8")
    assert "DOMPurify.sanitize" in md_util
    assert "'script'" in md_util
    assert "securityLevel: 'strict'" in md_comp

