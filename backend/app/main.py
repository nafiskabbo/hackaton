from __future__ import annotations

from fastapi import FastAPI

from app.api.decide import router as decide_router
from app.api.health import router as health_router
from app.core.logging import configure_logging
from app.core.metrics import RequestMetrics
from app.core.settings import Settings, get_settings
from app.state.session import SessionRegistry


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()
    configure_logging(resolved.log_level)

    app = FastAPI(
        title=resolved.service_name,
        version=resolved.version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = resolved
    app.state.registry = SessionRegistry()
    app.state.ruleset_cache = {}
    app.state.llm_rate_limits = {}
    app.state.llm_transport = None
    app.state.metrics = RequestMetrics()
    app.include_router(health_router)
    app.include_router(decide_router)
    return app


app = create_app()
