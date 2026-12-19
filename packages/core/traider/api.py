"""FastAPI application factory.

Route layout follows the normative table in the specification:

* ``/api/v1/...`` — the versioned product surface (jobs, catalog, research,
  market, feature pipelines, accounts, deployments, replay);
* the legacy-compatible paths kept by the spec matrix (``/api/models``,
  ``/api/accounts``, ``/api/screeners/runs`` …) are mounted by the same routers
  so the documented button matrix works regardless of prefix;
* ``/{spa_path:path}`` serves the built SPA in release mode, with Vite proxy
  handling dev.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from . import __version__
from .config import get_settings
from .db import acquire_write_ownership, get_databases, release_write_ownership
from .errors import install_error_handlers
from .jobs import get_job_manager
from .middleware import MutationGuardMiddleware, RequestContextMiddleware

DESCRIPTION = """\
Traider Pro — локальный продукт для исследования рынка Московской биржи и
виртуальной торговли. Один рынок (MOEX), один брокер (БКС, gated), произвольное
число виртуальных счетов. Без счёта доступны все исследования.

* строгие DTO: неизвестные поля отклоняются, деньги — точные decimal-строки;
* единый конверт ошибок ``code/message/field_errors/retryable/request_id``;
* тяжёлые операции — только через jobs (202 + SSE);
* мутации заявок требуют ``Idempotency-Key``.
"""


def create_app(*, start_runtime: bool = True) -> FastAPI:
    settings = get_settings()
    settings.ensure_dirs()
    databases = get_databases()

    app = FastAPI(
        title="Traider Pro API",
        version=__version__,
        description=DESCRIPTION,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        strict_content_type=True,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.databases = databases
    app.state.ownership_path = None
    app.state.runtime_started = False

    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(MutationGuardMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "PATCH", "PUT"],
        allow_headers=["Content-Type", "Idempotency-Key", "Last-Event-ID", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Last-Event-ID"],
    )

    install_error_handlers(app)
    _mount_routers(app)
    _mount_spa(app)

    if start_runtime:
        _start_runtime(app)

    return app


def _start_runtime(app: FastAPI) -> None:
    """Take the single-writer lock and start the scheduler + job dispatcher."""
    from .scheduler import get_scheduler
    from .services.bootstrap import (
        ensure_default_account,
        ensure_registry_account,
        seed_risk_profiles,
    )

    settings = app.state.settings
    lock_path = acquire_write_ownership(settings.data_dir, force=False)
    app.state.ownership_path = lock_path

    seed_risk_profiles()
    ensure_default_account()
    ensure_registry_account()

    manager = get_job_manager()
    manager.start()
    scheduler = get_scheduler()
    scheduler.start()
    app.state.runtime_started = True


def _mount_routers(app: FastAPI) -> None:
    from .routers import (
        accounts,
        ai_news,
        arena,
        catalog,
        data,
        deployments,
        feature_graphs,
        jobs,
        market,
        models,
        pipeline,
        portfolio,
        providers,
        renderers,
        screener,
        screens_alias,
        system,
        universes,
    )
    from .routers import cache as cache_router
    from .routers import fee_profiles as fee_profiles_router
    from .routers import research as research_router
    from .routers import simulations as simulations_router

    for module in (
        system,
        jobs,
        market,
        data,
        cache_router,
        catalog,
        screener,
        screens_alias,
        universes,
        feature_graphs,
        pipeline,
        research_router,
        models,
        fee_profiles_router,
        accounts,
        ai_news,
        portfolio,
        deployments,
        arena,
        providers,
        renderers,
        simulations_router,
    ):
        app.include_router(module.router)


def _mount_spa(app: FastAPI) -> None:
    """Serve the release SPA from one port; harmless when dist is absent."""
    from .routers.spa import router as spa_router

    app.include_router(spa_router)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Release the single-writer lock and stop worker threads on shutdown."""
    try:
        yield
    finally:
        from .jobs import reset_job_manager

        reset_job_manager()
        if app.state.ownership_path:
            release_write_ownership(app.state.ownership_path)
            app.state.ownership_path = None


# ---------------------------------------------------------------------------
# ASGI entry point
# ---------------------------------------------------------------------------
#
# ``uvicorn traider.api:app`` (used by compose.yaml, Dockerfile.release and the
# README) resolves the ``app`` attribute at import time. Creating it eagerly
# would take the single-writer lock and start workers merely by importing the
# module — which would break tests that build only ``create_app(start_runtime=
# False)``. A module-level ``__getattr__`` keeps the instance lazy: it is built
# with the runtime enabled exactly when the ASGI server asks for it.

_APP: FastAPI | None = None


def get_app() -> FastAPI:
    """Return the process-wide application, created with the runtime enabled."""
    global _APP
    if _APP is None:
        _APP = create_app(start_runtime=True)
    return _APP


def __getattr__(name: str) -> object:
    if name == "app":
        return get_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
