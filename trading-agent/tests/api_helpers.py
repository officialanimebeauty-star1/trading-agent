"""Shared helpers for Phase 5b API tests.

Uses FastAPI's TestClient when available (it needs httpx). If httpx is absent
(or TestClient import fails), falls back to a tiny ASGI call helper that runs
GET/POST requests without any HTTP client dependency.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from olamyad_agent.api.app import create_app
from olamyad_agent.api.events import EventBus
from olamyad_agent.db.base import Base

API_TOKEN = "test-api-token"
AUTH_HEADERS = {"X-API-Token": API_TOKEN}

try:  # pragma: no cover - depends on environment
    from fastapi.testclient import TestClient

    HAVE_TESTCLIENT = True
except Exception:  # pragma: no cover - optional httpx
    TestClient = None  # type: ignore[assignment]
    HAVE_TESTCLIENT = False


def make_api_engine():
    """In-memory SQLite engine shared across threads (TestClient runs in a worker thread)."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    return engine


def make_api_app(
    *,
    token: str | None = API_TOKEN,
    engine=None,
    event_bus: EventBus | None = None,
    oms: Any | None = None,
    oms_factory: Any | None = None,
    settings: Any | None = None,
):
    engine = engine or make_api_engine()
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    app = create_app(
        settings=settings,
        session_factory=factory,
        event_bus=event_bus or EventBus(),
        api_token=token,
        oms=oms,
        oms_factory=oms_factory,
    )
    return app, engine, factory


class _MinimalResponse:
    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.content = body
        self.text = body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text) if self.text else None


class MinimalAsgiClient:
    """Fallback client: enough ASGI to call GET/POST endpoints without httpx."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any | None = None,
    ) -> _MinimalResponse:
        raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        body = b""
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            if not any(k == b"content-type" for k, _ in raw_headers):
                raw_headers.append((b"content-type", b"application/json"))
        query = b""
        target_path = path
        if "?" in path:
            p, query = path.split("?", 1)
            target_path = p
            query = query.encode()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": target_path,
            "raw_path": target_path.encode(),
            "query_string": query,
            "headers": raw_headers,
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }
        sent = False
        captured: dict[str, Any] = {"status": 500, "body": b""}

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
            elif message["type"] == "http.response.body":
                captured["body"] += message.get("body", b"")

        asyncio.run(self.app(scope, receive, send))
        return _MinimalResponse(captured["status"], captured["body"])

    def get(self, path: str, *, headers: dict[str, str] | None = None) -> _MinimalResponse:
        return self.request("GET", path, headers=headers)

    def post(
        self,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any | None = None,
    ) -> _MinimalResponse:
        return self.request("POST", path, headers=headers, json_body=json)


def make_client(app: Any):
    """TestClient when httpx is installed, otherwise the minimal ASGI client."""
    if HAVE_TESTCLIENT:
        return TestClient(app)
    return MinimalAsgiClient(app)  # pragma: no cover - fallback


__all__ = [
    "API_TOKEN",
    "AUTH_HEADERS",
    "HAVE_TESTCLIENT",
    "MinimalAsgiClient",
    "make_api_app",
    "make_api_engine",
    "make_client",
]
