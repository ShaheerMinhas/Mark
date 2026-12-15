"""Mark — lead discovery platform."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from backend.config import CORS_ORIGINS, INLINE_WORKER, LOG_LEVEL
from backend.database import engine, init_db
from backend.mcp_server import router as mcp_router
from backend.observability import configure_logging
from backend.routers import (
    api_keys,
    auth,
    cache,
    crm,
    discovery_control,
    discovery_spend,
    organizations,
    people,
    platform,
    public_v1,
    search_jobs,
    searches,
)

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIST = ROOT / "frontend" / "dist"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging(LOG_LEVEL)
    init_db()
    workers = []
    if INLINE_WORKER:
        # Keeps the current single-service Railway deployment working. Set
        # MARK_INLINE_WORKER=0 once a dedicated worker service is running.
        from backend.worker import start_inline_workers, stop_inline_workers

        workers = start_inline_workers()
    try:
        yield
    finally:
        if workers:
            stop_inline_workers()


app = FastAPI(
    title="Mark",
    description=(
        "Lead discovery via public web search — no LinkedIn login required. "
        "The versioned leads API is under /api/v1. Interactive docs for humans: "
        "https://markdiscovery.netlify.app/docs"
    ),
    version="2.3.0",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    servers=[
        {
            "url": "https://web-production-8148bf.up.railway.app",
            "description": "Production",
        }
    ],
)

_origins = [o.strip() for o in CORS_ORIGINS.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(searches.router)
app.include_router(search_jobs.router)
app.include_router(organizations.router)
app.include_router(people.router)
app.include_router(crm.router)
app.include_router(platform.router)
app.include_router(cache.router)
app.include_router(discovery_control.router)
app.include_router(discovery_spend.router)
app.include_router(public_v1.router)
app.include_router(api_keys.router)
app.include_router(mcp_router)


def _openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        servers=app.servers,
    )
    components = schema.setdefault("components", {})
    schemes = components.setdefault("securitySchemes", {})
    schemes["BearerApiKey"] = {
        "type": "http",
        "scheme": "bearer",
        "description": "Mark API key (mk_live_...). Account session tokens are not accepted on /api/v1.",
    }
    schemes["ApiKeyHeader"] = {
        "type": "apiKey",
        "in": "header",
        "name": "X-Api-Key",
        "description": "Mark API key. Use this or Authorization: Bearer.",
    }
    for path, methods in schema.get("paths", {}).items():
        if not path.startswith("/api/v1/leads"):
            continue
        for operation in methods.values():
            if isinstance(operation, dict):
                # Either scheme is enough. OpenAPI treats a list of scheme objects as OR.
                operation["security"] = [{"BearerApiKey": []}, {"ApiKeyHeader": []}]
    app.openapi_schema = schema
    return schema


app.openapi = _openapi


@app.get("/api/health")
def health():
    from sqlalchemy import text

    from backend.database import SessionLocal
    from backend.services.discovery_engine.heartbeat import worker_health
    from backend.services.discovery_engine.settings import ensure_settings

    database = "ok"
    worker = {"status": "unknown"}
    public_search = "off"
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db = SessionLocal()
        try:
            settings = ensure_settings(db)
            db.commit()
            worker = worker_health(db)
            public_search = "intent_on_network_blocked" if settings.allow_public_search else "off"
        finally:
            db.close()
    except Exception:
        database = "error"
    return {
        "status": "ok" if database == "ok" else "degraded",
        "product": "Mark",
        "version": "2.3.0",
        "linkedin_login_required": False,
        "database": database,
        "discovery_worker": worker.get("status"),
        "live_public_search": public_search,
    }


# Serve React production build
if FRONTEND_DIST.exists():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def index():
        return FileResponse(FRONTEND_DIST / "index.html")


_DOCS_SITE = "https://markdiscovery.netlify.app/docs"


@app.get("/docs", include_in_schema=False)
@app.get("/docs/{path:path}", include_in_schema=False)
def developer_docs(path: str = ""):
    """Human documentation. The built frontend serves it; otherwise send people to the public site."""
    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    target = _DOCS_SITE if not path else f"{_DOCS_SITE}/{path}"
    return RedirectResponse(target, status_code=307)
