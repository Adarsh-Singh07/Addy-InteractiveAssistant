"""
FastAPI application factory.
# Triggering auto-deploy via GitHub Actions

Startup sequence:
1. Load settings from environment
2. Configure structured logging
3. Register routes
4. Start lifespan tasks (SQLite init + session-mailer background loop)

All providers are initialised lazily (in route handlers) to avoid
startup failures from missing API keys during testing.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.routes.health import router as health_router
from app.api.routes.voice import router as voice_router
from app.api.routes.auth import router as auth_router
from app.api.routes.chat import router as chat_router
from app.config.settings import get_settings
from app.observability.logging import get_logger, setup_logging

settings = get_settings()
setup_logging(level=settings.log_level, fmt=settings.log_format)
log = get_logger(__name__)

# How often the session-mailer scans for new public conversations to email.
SESSION_MAILER_INTERVAL_S = 120  # 2 minutes


async def _session_mailer_loop() -> None:
    """
    Background loop: every SESSION_MAILER_INTERVAL_S seconds, find public
    Addy/Nova conversations that haven't been emailed yet and send Adarsh a
    transcript summary. Runs for the lifetime of the service.
    """
    from app.jobs.session_mailer import process_pending_sessions

    log.info("Session mailer background loop started", interval_s=SESSION_MAILER_INTERVAL_S)
    while True:
        try:
            await asyncio.sleep(SESSION_MAILER_INTERVAL_S)
            # Run the blocking DB + SMTP work in a thread so we don't stall the event loop
            result = await asyncio.to_thread(process_pending_sessions, 5)
            if result.get("sent", 0) > 0:
                log.info(
                    "Session mailer sent summary email(s)",
                    sent=result.get("sent"),
                    session_ids=[d.get("session_id") for d in result.get("details", []) if d.get("status") == "sent"],
                )
        except asyncio.CancelledError:
            log.info("Session mailer loop cancelled")
            break
        except Exception as exc:
            log.error("Session mailer loop error", error=str(exc))


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info(
        "Addy starting",
        agent=settings.agent_name,
        user=settings.user_name,
        llm=settings.llm_provider,
        env=settings.app_env,
    )
    try:
        from app.db import init_db
        init_db()
        log.info("SQLite database initialized successfully")
    except Exception as exc:
        log.error("Failed to initialize SQLite database", error=str(exc))

    # Start the background session-mailer loop
    mailer_task = asyncio.create_task(_session_mailer_loop())
    log.info("Background session-mailer task started")

    from app.atlas import dispatch_loop
    atlas_task = asyncio.create_task(dispatch_loop())
    yield
    atlas_task.cancel()
    await asyncio.gather(atlas_task, return_exceptions=True)

    # Shut the loop down cleanly on service stop
    mailer_task.cancel()
    try:
        await mailer_task
    except asyncio.CancelledError:
        pass
    log.info("Addy shutting down")



def create_app() -> FastAPI:
    app = FastAPI(
        title=f"{settings.agent_name} Voice Agent",
        description="Personal AI voice assistant for Adarsh",
        version="1.0.0-phase1",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    # CORS — allow frontend origin
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Routes
    app.include_router(health_router)
    app.include_router(voice_router)
    app.include_router(auth_router)
    app.include_router(chat_router)

    return app


app = create_app()

