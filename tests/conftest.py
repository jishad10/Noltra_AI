from __future__ import annotations

import json
import time

import httpx
import jwt
import pytest

from src.config import settings

TEST_JWT_SECRET = "test-jwt-secret-at-least-32-characters-long"


@pytest.fixture(autouse=True)
def _jwt_secret(monkeypatch):
    monkeypatch.setattr(settings, "jwt_access_secret", TEST_JWT_SECRET)


@pytest.fixture(autouse=True)
def _plain_text_replies(monkeypatch):
    """Behaviour tests compare reply text; the HTML rendering has its own tests
    (tests/test_reply_format.py)."""
    monkeypatch.setattr(settings, "chat_reply_format", "text")


@pytest.fixture(autouse=True)
def _agent_catalog_store_path(tmp_path, monkeypatch):
    """Keep every test's AgentCatalogStore off the real repo `data/` directory,
    including the one FastAPI's lifespan builds by default for tests that never
    override `get_agent_catalog`."""
    monkeypatch.setattr(settings, "agent_catalog_store_path", str(tmp_path / "agent_catalog.json"))
    monkeypatch.setattr(settings, "analysis_cache_path", str(tmp_path / "analysis_cache.json"))
    monkeypatch.setattr(settings, "briefing_idempotency_db_path", str(tmp_path / "briefing_idempotency.sqlite3"))
    monkeypatch.setattr(settings, "chat_idempotency_db_path", str(tmp_path / "chat_idempotency.sqlite3"))


class FakeMainBackend:
    """Stands in for Main Backend in tests. Agent tools read real data over HTTP
    (src/tools/backend.py); a test registers the responses it needs with `on()`.
    Any other request fails the test - tests must never reach a live service."""

    BASE = "https://main.test"

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, object]] = {}
        self.calls: list[dict] = []
        self.unexpected: list[str] = []

    def on(self, path: str, body: object, status: int = 200) -> None:
        self.routes[path] = (status, body)

    def get(self, url: str, headers=None, params=None, timeout=None):
        path = url[len(self.BASE):] if url.startswith(self.BASE) else url
        self.calls.append({"path": path, "params": dict(params or {}), "headers": dict(headers or {})})
        if path not in self.routes:
            self.unexpected.append(path)
            raise httpx.ConnectError(f"blocked unexpected request to {path}")
        status, body = self.routes[path]
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def main_backend(monkeypatch):
    from src.tools import backend

    fake = FakeMainBackend()
    monkeypatch.setattr(settings, "backend_api_url", FakeMainBackend.BASE)
    monkeypatch.setattr(backend.httpx, "get", fake.get)
    yield fake
    assert not fake.unexpected, f"tests must not reach a live service: {fake.unexpected}"


def make_token(
    user_id: str = "user-1",
    organization_id: str = "org-1",
    exp_delta: int = 3600,
    secret: str = TEST_JWT_SECRET,
    algorithm: str = "HS256",
    **extra_claims,
) -> str:
    payload = {"sub": user_id, "organizationId": organization_id, "exp": int(time.time()) + exp_delta, **extra_claims}
    return jwt.encode(payload, secret, algorithm=algorithm)


def auth_headers(**kwargs) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(**kwargs)}"}


def sse_events(body: str) -> list[tuple[str, dict]]:
    """Parse a /api/v1/ai/chat Server-Sent Events body into (event, data) pairs, skipping keep-alives."""
    events = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "data" in fields:
            events.append((fields.get("event", "message"), json.loads(fields["data"])))
    return events


