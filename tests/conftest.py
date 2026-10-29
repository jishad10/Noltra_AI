from __future__ import annotations

import json
import time

import jwt
import pytest

from src.config import settings

TEST_JWT_SECRET = "test-jwt-secret-at-least-32-characters-long"


@pytest.fixture(autouse=True)
def _jwt_secret(monkeypatch):
    monkeypatch.setattr(settings, "jwt_access_secret", TEST_JWT_SECRET)


@pytest.fixture(autouse=True)
def _agent_catalog_store_path(tmp_path, monkeypatch):
    """Keep every test's AgentCatalogStore off the real repo `data/` directory,
    including the one FastAPI's lifespan builds by default for tests that never
    override `get_agent_catalog`."""
    monkeypatch.setattr(settings, "agent_catalog_store_path", str(tmp_path / "agent_catalog.json"))
    monkeypatch.setattr(settings, "analysis_cache_path", str(tmp_path / "analysis_cache.json"))
    monkeypatch.setattr(settings, "briefing_idempotency_db_path", str(tmp_path / "briefing_idempotency.sqlite3"))
    monkeypatch.setattr(settings, "chat_idempotency_db_path", str(tmp_path / "chat_idempotency.sqlite3"))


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
    """Parse a /api/v1/chat Server-Sent Events body into (event, data) pairs, skipping keep-alives."""
    events = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "data" in fields:
            events.append((fields.get("event", "message"), json.loads(fields["data"])))
    return events


def chat_result(body: str) -> dict:
    """The final ChatResponse carried by the last `result` event of a /api/v1/chat stream."""
    event, data = sse_events(body)[-1]
    assert event == "result", (event, data)
    return data
