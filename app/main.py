"""ARIA backend entrypoint:  uvicorn app.main:app --host 0.0.0.0 --port 8000"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from . import scheduler
from .config import get_config
from .db import SessionLocal, init_db
from .integrations.registry import get_registry
from .routers import admin, cron, dashboard, tools, webhooks
from .seed import seed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("aria")


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = get_config()
    if cfg.sentry_dsn:
        try:
            import sentry_sdk
            sentry_sdk.init(dsn=cfg.sentry_dsn, environment=cfg.env, traces_sample_rate=0.05)
        except ImportError:
            log.warning("SENTRY_DSN set but sentry-sdk not installed")
    if cfg.is_prod:
        weak = [n for n, v in (("SECRET_KEY", cfg.secret_key == "change-me-in-production"),
                               ("TOOLS_SHARED_SECRET", not cfg.tools_shared_secret),
                               ("ELEVENLABS_WEBHOOK_SECRET", not cfg.elevenlabs_webhook_secret)) if v]
        if weak:
            raise RuntimeError(f"Refusing to start in production without: {', '.join(weak)}")
    init_db()
    with SessionLocal() as db:
        seed(db)
    log.info("Integrations: %s", get_registry().status())
    if cfg.scheduler_mode == "inprocess":
        scheduler.start()
    yield
    scheduler.stop()


def create_app() -> FastAPI:
    cfg = get_config()
    app = FastAPI(
        title="Ambe ARIA — AI Outbound Voice Agent Backend", version="1.0.0", lifespan=lifespan,
        description=("Backend for ARIA (ElevenLabs Agents): dialer + compliance gate, in-call tools API, post-call webhook, "
                     "scheduling, JobDiva handoff, notifications, and the admin-dashboard API. "
                     "Dashboard auth: POST /api/v1/auth/login -> `Authorization: Bearer <jwt>`."),
    )
    origins = [o.strip() for o in cfg.cors_origins.split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=origins != ["*"], allow_methods=["*"], allow_headers=["*"])

    @app.get("/healthz", tags=["Health"], summary="Liveness")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/readyz", tags=["Health"], summary="Readiness (database reachable)")
    def readyz() -> dict:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        return {"ok": True, "integrations": get_registry().status()}

    app.include_router(admin.router)
    app.include_router(dashboard.router)
    app.include_router(tools.router)
    app.include_router(webhooks.router)
    app.include_router(cron.router)
    if not cfg.is_prod:
        from .routers import dev
        app.include_router(dev.router)
    return app


app = create_app()
