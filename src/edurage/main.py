"""FastAPI application entry point."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import edurage
from edurage.api.auth import ensure_bootstrap_admin, validate_auth_settings
from edurage.api.errors import install_exception_handlers
from edurage.api.middleware import IPRateLimiter, RequestControlsMiddleware
from edurage.api.v1.router import router as api_v1_router
from edurage.core.config import Settings, get_settings
from edurage.core.logging import configure_logging
from edurage.courses.sync import sync_course_packs_from_settings
from edurage.db.engine import get_engine, get_session_factory
from edurage.db.migrations import ensure_schema
from edurage.db.models import Base
from edurage.llm.client import close_async_llm_clients
from edurage.rag.reranker import close_async_rerank_clients
from edurage.rag.web_search import close_async_web_search_clients
from edurage.vector.qdrant_client import close_async_qdrant_clients

logger = logging.getLogger(__name__)

# Startup work runs once per process: repeated TestClient instances must not
# re-run the database bootstrap, and a failed attempt is not retried in a loop.
_database_bootstrapped = False


def bootstrap_database(settings: Settings) -> None:
    """Create tables, apply additive migrations and load course-pack metadata.

    ``Base.metadata.create_all`` never alters existing tables, so the explicit
    :func:`edurage.db.migrations.ensure_schema` call upgrades databases created
    before the course-catalog columns existed. Both steps are idempotent, which
    keeps this safe to run on every start.
    """

    engine = get_engine(settings.postgres_dsn)
    Base.metadata.create_all(engine)
    applied = ensure_schema(engine)
    if applied:
        logger.info("applied database migrations: %s", ", ".join(applied))
    counts = sync_course_packs_from_settings(settings)
    logger.info("course packs synchronized on startup: %s", counts)
    ensure_bootstrap_admin(get_session_factory(settings), settings)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Best-effort database bootstrap; API startup is never blocked by it."""

    global _database_bootstrapped
    settings = getattr(application.state, "settings", None) or get_settings()
    validate_auth_settings(settings)
    if not _database_bootstrapped:
        _database_bootstrapped = True
        try:
            await asyncio.to_thread(bootstrap_database, settings)
        except Exception as exc:  # startup must stay resilient
            logger.warning(
                "database bootstrap skipped, continuing with the existing state: %s",
                exc,
                exc_info=True,
            )
    try:
        yield
    finally:
        await close_async_llm_clients()
        await close_async_rerank_clients()
        await close_async_web_search_clients()
        await close_async_qdrant_clients()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the EduRAG FastAPI application."""

    resolved_settings = settings or get_settings()
    validate_auth_settings(resolved_settings)
    configure_logging(resolved_settings.log_level)

    application = FastAPI(
        title="EduRAG",
        version=edurage.__version__,
        description="Multi-course multimodal RAG platform for laboratory teaching.",
        lifespan=lifespan,
    )
    application.state.settings = resolved_settings
    application.state.login_limiter = IPRateLimiter(
        resolved_settings.auth_login_rate_limit_per_minute,
        max_ips=resolved_settings.rate_limit_max_ips,
    )
    application.include_router(api_v1_router, prefix="/api/v1")
    application.add_middleware(
        RequestControlsMiddleware,
        rate_limit=resolved_settings.api_rate_limit_per_minute,
        max_concurrency=resolved_settings.api_max_concurrency,
        max_ips=resolved_settings.rate_limit_max_ips,
        trust_proxy_headers=resolved_settings.trust_proxy_headers,
    )
    cors_allowlist = [
        origin.strip()
        for origin in (resolved_settings.cors_origins or "").split(",")
        if origin.strip()
    ]
    if cors_allowlist:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=cors_allowlist,
            allow_credentials=True,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Session-ID", "X-Request-ID"],
            expose_headers=["X-Request-ID"],
        )
    install_exception_handlers(application)
    return application


app = create_app()
