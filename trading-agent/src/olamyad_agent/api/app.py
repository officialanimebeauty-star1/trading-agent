"""FastAPI application (Phase 5b): health, status, trading reads, controls, WS.

Auth: a single API token (``API_TOKEN`` env / ``api_token`` setting) required in
the ``X-API-Token`` header (or ``Authorization: Bearer <token>``; for the
WebSocket also ``?token=``). Empty token fails closed. ``/health`` is public.

The app is built by :func:`create_app` so tests can inject a session factory,
an event bus and a token; the module-level ``app`` is the default instance
uvicorn serves (``olamyad_agent.api.app:app``).
"""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from .. import __version__
from ..config import Settings, get_settings
from ..logging_config import setup_logging
from .events import EventBus
from .routes import (
    configured_api_token,
    control_router,
    signals_router,
    system_router,
    trading_router,
)

setup_logging(get_settings().log_level, get_settings().log_json)


def _ws_token(websocket: WebSocket) -> str | None:
    token = websocket.query_params.get("token")
    if token:
        return token.strip()
    header = websocket.headers.get("x-api-token")
    if header:
        return header.strip()
    authorization = websocket.headers.get("authorization")
    if authorization:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    return None


def create_app(
    *,
    settings: Settings | None = None,
    session_factory: Any | None = None,
    event_bus: EventBus | None = None,
    api_token: str | None = None,
    oms: Any | None = None,
    oms_factory: Any | None = None,
) -> FastAPI:
    """Build the API app with optional injected dependencies (tests, embedding)."""
    app = FastAPI(title="Olamyad Agent", version=__version__)
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.event_bus = event_bus or EventBus()
    app.state.api_token = api_token
    app.state.oms = oms
    app.state.oms_factory = oms_factory

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    def health() -> dict[str, object]:
        """Liveness endpoint. Does not touch the database so it stays green if storage hiccups."""
        settings_now = app.state.settings
        return {
            "status": "ok",
            "version": __version__,
            "env": settings_now.app_env if settings_now is not None else get_settings().app_env,
            "mode": settings_now.mode.value if settings_now is not None else get_settings().mode.value,
        }

    app.include_router(system_router)
    app.include_router(signals_router)
    app.include_router(trading_router)
    app.include_router(control_router)

    @app.websocket("/ws")
    async def ws_stream(websocket: WebSocket) -> None:
        expected = configured_api_token(app)
        provided = _ws_token(websocket)
        if not expected or not provided or not secrets.compare_digest(expected, provided):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        bus: EventBus = app.state.event_bus
        queue = bus.subscribe()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30.0)
                except asyncio.TimeoutError:
                    await websocket.send_json({"type": "heartbeat", "data": {}, "ts": None})
                    continue
                await websocket.send_json(event)
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass
        finally:
            bus.unsubscribe(queue)

    return app


# Module-level default app for `uvicorn olamyad_agent.api.app:app`.
# Settings (including api_token and database_url) are resolved lazily per request.
app = create_app()


__all__ = ["app", "create_app"]
