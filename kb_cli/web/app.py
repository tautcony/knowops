"""FastAPI application factory and SPA static file hosting for kb-cli web."""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from kb_cli.core.envelope import KBError
from kb_cli.web.config_api import router as config_router
from kb_cli.web.docs_api import router as docs_router
from kb_cli.web.extraction_api import router as extraction_router
from kb_cli.core.extraction.queue import (
    get_latest_worker_heartbeat,
    get_worker_summary,
    local_host_slug,
    open_jobs_db,
)
from kb_cli.core.extraction.worker import run_worker
from kb_cli.web.graph_api import router as graph_router
from kb_cli.web.pricing_api import router as pricing_router
from kb_cli.web.sync_jobs import resume_sync_jobs

STATIC_DIR = Path(__file__).resolve().parent / "static"
logger = logging.getLogger("kb_cli.web")


def _status_for_kb_error(exc: KBError) -> int:
    code = exc.code.upper()
    if code in ("INDEX_REBUILDING", "INDEX_REFRESH_PENDING", "GRAPH_PROJECTION_PENDING"):
        return 503
    if "NOT_FOUND" in code:
        return 404
    # A damaged decision store conflicts with the write just like a stale revision.
    if "CONFLICT" in code or code in (
        "EDGE_REVIEWS_CORRUPT",
        "REVISION_MISMATCH",
        "DOC_DEPRECATED",
        "JOB_NOT_RETRYABLE",
        "INVALID_JOB_STATE",
        "JOB_ALREADY_ACTIVE",
    ):
        return 409
    if code == "REVISION_REQUIRED":
        return 422
    if code in ("INDEX_NOT_READY", "AST_NOT_READY", "NO_PROPOSED_CHANGES", "INVALID_ARGUMENTS", "INVALID_STATUS", "INVALID_MODE", "PLAINTEXT_SECRET_FORBIDDEN"):
        return 400
    return 400


def create_app(
    workspace_root: Path,
    static_dir: Path | None = None,
    *,
    auth_token: str | None = None,
    start_builtin_worker: bool = True,
) -> FastAPI:
    """Create FastAPI app bound to a kb-cli workspace root.

    Without an ``auth_token`` the app trusts its caller and must only be bound to loopback
    (the CLI enforces that). Supplying a token makes every ``/api`` route except ``/api/health``
    require ``X-KB-Token`` (or ``Authorization: Bearer``), which is what remote workers use.
    """
    root = workspace_root.resolve()
    spa_dir = (static_dir or STATIC_DIR).resolve()
    token = (auth_token or "").strip()
    spa_headers = None if token else {
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Embedder-Policy": "credentialless",
    }

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop_event: threading.Event | None = None
        worker_thread: threading.Thread | None = None
        if start_builtin_worker:
            host_slug = local_host_slug()
            stop_event = threading.Event()
            ready_event = threading.Event()

            def _run_builtin_worker() -> None:
                try:
                    run_worker(
                        root,
                        worker_id=f"worker-web-{host_slug}",
                        group_id=f"web-{host_slug}",
                        group_type="web",
                        poll_interval=0.5,
                        stop_event=stop_event,
                        ready_event=ready_event,
                    )
                except Exception:
                    logger.exception("Built-in web worker stopped with an error")
                    ready_event.set()

            worker_thread = threading.Thread(
                target=_run_builtin_worker,
                name="kb-web-builtin-worker",
                daemon=True,
            )
            worker_thread.start()
            ready_event.wait(timeout=2.0)
        try:
            logger.info("Web lifespan starting for %s", root)
            resume_sync_jobs(root)
            yield
        finally:
            logger.info("Web lifespan stopping for %s", root)
            if stop_event is not None:
                stop_event.set()
            if worker_thread is not None:
                worker_thread.join(timeout=5.0)

    app = FastAPI(title="kb-cli Web", version="0.1.0", docs_url="/api/docs-openapi", redoc_url=None, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.workspace_root = root
    app.state.static_dir = spa_dir
    app.state.auth_token = token

    @app.middleware("http")
    async def require_token(request: Request, call_next: Any) -> Any:
        if token and request.url.path.startswith("/api/") and request.url.path != "/api/health":
            supplied = request.headers.get("x-kb-token") or ""
            if not supplied:
                authorization = request.headers.get("authorization") or ""
                if authorization.lower().startswith("bearer "):
                    supplied = authorization[7:].strip()
            if not hmac.compare_digest(supplied, token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": {"code": "UNAUTHORIZED", "message": "Missing or invalid kb-cli access token."}},
                )
        return await call_next(request)

    @app.exception_handler(KBError)
    async def kb_error_handler(_request: Request, exc: KBError) -> JSONResponse:
        return JSONResponse(
            status_code=_status_for_kb_error(exc),
            content={"detail": {"code": exc.code, "message": exc.message, **(exc.details or {})}},
        )

    @app.get("/api/health")
    def api_health(request: Request) -> dict[str, Any]:
        ws = Path(request.app.state.workspace_root)
        conn = open_jobs_db(ws)
        try:
            hb = get_latest_worker_heartbeat(conn)
            summary = get_worker_summary(conn)
        finally:
            conn.close()
        return {"ok": True, "workspace_root": str(ws), "worker_heartbeat": hb, "worker_summary": summary}

    app.include_router(docs_router)
    app.include_router(extraction_router)
    app.include_router(graph_router)
    app.include_router(config_router)
    app.include_router(pricing_router)

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str) -> Any:
        if full_path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": {"code": "NOT_FOUND", "message": "API endpoint not found."}})

        if spa_dir.is_dir():
            if full_path:
                candidate = (spa_dir / full_path).resolve()
                if str(candidate).startswith(str(spa_dir) + os.sep) and candidate.is_file():
                    return FileResponse(candidate, headers=spa_headers)
            index_file = spa_dir / "index.html"
            if index_file.is_file():
                if not token:
                    return FileResponse(index_file, headers=spa_headers)
                # Hand the token to the same-origin UI so its fetch calls can authenticate.
                html = index_file.read_text(encoding="utf-8")
                inject = f"<script>window.__KB_TOKEN__={json.dumps(token)};</script>"
                if "</head>" in html:
                    html = html.replace("</head>", f"{inject}</head>", 1)
                else:
                    html = inject + html
                return HTMLResponse(html)

        return JSONResponse(
            status_code=200,
            content={"message": "kb-cli Web API is running. From a source checkout, start the UI with npm --prefix web run dev."},
        )

    return app
