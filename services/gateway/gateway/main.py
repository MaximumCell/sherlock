"""Sherlock server: the one process of the deployment (see docs/PLAN-single-service.md).

It serves the HTTP API (commands, reads, live updates, uploads), signs people in, and runs the
queue drainers in-process. State lives in Postgres, so the process may restart at any time.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sherlock_core import config
from sherlock_core.db.migrate import migrate
from sherlock_core.models import ModuleInfo
from sherlock_core.modules import all_modules
from sherlock_core.platforms import all_platforms
from sherlock_core.store import get_store
from starlette.exceptions import HTTPException as StarletteHTTPException

from gateway import wake
from gateway.logs import setup_logging
from gateway.realtime import Listener, make_broker
from gateway.routers import admin, cases, correlations, events, geo, queue, reads, uploads
from gateway.routers import auth as auth_routes
from gateway.runner import Runner
from gateway.schemas import Health, PlatformOut

log = logging.getLogger("sherlock.gateway")
access = logging.getLogger("sherlock.gateway.access")

LOCAL_ORIGINS = ["http://localhost:3000", "http://127.0.0.1:3000"]


def check_settings() -> None:
    """Log (never crash on) the settings the server cannot do without."""
    if not config.INTERNAL_SECRET:
        log.error("INTERNAL_SECRET is not set: signed photo links and visitor hashing will fail")
    if not config.PUBLIC_BASE_URL:
        log.error("PUBLIC_BASE_URL is not set: signed photo links will have no host")
    if not config.JWT_SECRET:
        log.error("JWT_SECRET is not set: nobody can sign in (no tokens are issued)")


def create_app(*, background: bool | None = None) -> FastAPI:
    """`background` starts the Postgres change listener and the queue drainers (default: when
    DATABASE_URL is set, so unit tests with an in-memory store do not run jobs)."""
    run_background = bool(config.DATABASE_URL) if background is None else background

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        check_settings()
        broker = make_broker(get_store)
        app.state.broker = broker
        listener: Listener | None = None
        runner: Runner | None = None
        if run_background:
            if config.DATABASE_URL:
                applied = await asyncio.to_thread(migrate, config.DATABASE_URL)
                if applied:
                    log.info("applied migrations", extra={"versions": applied})
                listener = Listener(config.DATABASE_URL, broker)
                listener.start()
            runner = Runner()
            runner.start()
            wake.set_runner(runner)
            log.info("queue drainers started", extra={"queues": sorted(runner.drainers)})
        app.state.runner = runner
        try:
            yield
        finally:
            broker.close()          # end the open event streams first so shutdown is not held up
            if runner is not None:
                wake.set_runner(None)
                await runner.stop()
            if listener is not None:
                await listener.stop()

    app = FastAPI(
        title="Sherlock",
        version="2.0.0",
        description="Sherlock OSINT server: cases, scans, review, report, agent, sign-in, live updates.",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception:
            # Answer here (inside the CORS layer) so the browser can read the error.
            log.exception("unhandled error", extra={"method": request.method, "path": request.url.path})
            response = JSONResponse({"detail": "Internal server error"}, status_code=500)
        principal = getattr(request.state, "principal", None)
        access.info("request", extra={
            "method": request.method, "path": request.url.path, "status": status,
            "ms": round((time.perf_counter() - start) * 1000, 1),
            "principal": getattr(principal, "user_id", None),
            "anonymous": getattr(principal, "is_anonymous", None),
        })
        return response

    # Added last so it is the outermost layer and also covers error responses.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(dict.fromkeys(LOCAL_ORIGINS + config.FRONTEND_ORIGINS)),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        body = {**getattr(exc, "extra", {}), "detail": detail}   # SearchRefused may add fields
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        parts = []
        for err in exc.errors():
            where = ".".join(str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path"))
            parts.append(f"{where}: {err.get('msg')}" if where else str(err.get("msg")))
        return JSONResponse({"detail": "; ".join(parts) or "invalid request"}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception):
        # Normally the middleware above answers first; this is the documented fallback.
        log.error("unhandled error", exc_info=exc, extra={"method": request.method, "path": request.url.path})
        return JSONResponse({"detail": "Internal server error"}, status_code=500)

    @app.get("/health", response_model=Health, tags=["meta"])
    async def health(request: Request):
        def db_ok() -> bool:
            try:
                get_store().count_active_jobs()
                return True
            except Exception:
                return False

        runner = getattr(request.app.state, "runner", None)
        return {"ok": True, "service": "sherlock", "db": await asyncio.to_thread(db_ok),
                "queues": runner.status() if runner else {}}

    @app.get("/modules", response_model=list[ModuleInfo], tags=["meta"])
    def modules():
        return [m.info() for m in all_modules()]

    @app.get("/platforms", response_model=list[PlatformOut], tags=["meta"])
    def platforms(response: Response):
        """Display metadata (label, domain, category) per platform, for icons. Public and static."""
        response.headers["Cache-Control"] = "public, max-age=86400"
        return all_platforms()

    app.include_router(auth_routes.router)
    app.include_router(reads.router)
    app.include_router(events.router)
    app.include_router(uploads.router)
    app.include_router(cases.router)
    app.include_router(correlations.router)
    app.include_router(geo.router)
    app.include_router(queue.router)
    app.include_router(admin.router)
    return app


setup_logging()
app = create_app()
