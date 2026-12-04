"""FastAPI application factory and SPA static file hosting for kb-cli web."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from kb_cli.core.envelope import KBError
from kb_cli.web.config_api import router as config_router
from kb_cli.web.docs_api import router as docs_router
from kb_cli.web.extraction_api import router as extraction_router
from kb_cli.web.extraction_store import get_latest_worker_heartbeat, get_worker_summary, open_jobs_db
from kb_cli.web.graph_api import router as graph_router
from kb_cli.web.pricing_api import router as pricing_router
from kb_cli.web.sync_jobs import resume_sync_jobs

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _status_for_kb_error(exc: KBError) -> int:
    code = exc.code.upper()
    if "NOT_FOUND" in code:
        return 404
    if "CONFLICT" in code:
        return 409
    if code in ("INDEX_NOT_READY", "CODEGRAPH_NOT_READY", "NO_PROPOSED_CHANGES", "INVALID_ARGUMENTS", "INVALID_STATUS", "INVALID_MODE", "PLAINTEXT_SECRET_FORBIDDEN"):
        return 400
    return 400


def create_app(workspace_root: Path, static_dir: Path | None = None) -> FastAPI:
    """Create FastAPI app bound to a kb-cli workspace root (no auth, loopback-only)."""
    root = workspace_root.resolve()
    spa_dir = (static_dir or STATIC_DIR).resolve()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        resume_sync_jobs(root)
        yield

    app = FastAPI(title="kb-cli Web", version="0.1.0", docs_url="/api/docs-openapi", redoc_url=None, lifespan=lifespan)
    app.state.workspace_root = root
    app.state.static_dir = spa_dir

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
                    return FileResponse(candidate)
            index_file = spa_dir / "index.html"
            if index_file.is_file():
                return FileResponse(index_file)

        return JSONResponse(
            status_code=200,
            content={"message": "kb-cli Web API is running. From a source checkout, start the UI with npm --prefix web run dev."},
        )

    return app
