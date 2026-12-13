"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api import anomalies as anomalies_api
from app.api import health as health_api
from app.api import logs as logs_api
from app.api import settings as settings_api
from app.api import webhooks as webhooks_api
from app.config import get_settings
from app.security import auth_enabled
from app.database import get_db, init_db, is_missing_schema, repair_schema
from app.errors import register_error_handlers

settings = get_settings()

# Show the app's own log lines (incidents raised, webhook results) next to uvicorn's.
logging.basicConfig(level=logging.INFO, format="%(levelname)s:     [%(name)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per webhook attempt is noise


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title=settings.app_name,
    version=settings.version,
    description="SRE log anomaly detector: parses logs, detects error spikes, fires webhooks.",
    lifespan=lifespan,
)
register_error_handlers(app)
app.include_router(logs_api.router)
app.include_router(health_api.router)
app.include_router(anomalies_api.router)
app.include_router(settings_api.router)
app.include_router(webhooks_api.router)

STATIC_DIR = Path(__file__).parent / "static"


class RevalidatedStaticFiles(StaticFiles):
    """Static files the browser must revalidate (cheap 304 via ETag), so an updated
    dashboard.js is picked up on the next page load instead of a stale cached copy."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", RevalidatedStaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    """The dashboard: a static page that reads the JSON API."""
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health", tags=["system"])
def health(db: Session = Depends(get_db)) -> dict:
    """Liveness and readiness check: confirms the API is up and the database responds."""
    try:
        db.execute(text("SELECT 1 FROM log_entries LIMIT 1"))  # also proves the tables exist
        db_status = "ok"
    except Exception as exc:
        db.rollback()
        if is_missing_schema(exc):
            repair_schema()
            db_status = "repaired: tables were missing and have been recreated (empty)"
        else:
            db_status = f"error: {exc.__class__.__name__}"

    return {
        "status": "ok" if db_status == "ok" or db_status.startswith("repaired") else "degraded",
        "service": settings.app_name,
        "version": settings.version,
        "database": db_status,
        "auth": "api_key" if auth_enabled() else "disabled",  # write endpoints need X-API-Key when "api_key"
        "time": datetime.now(timezone.utc).isoformat(),
    }
