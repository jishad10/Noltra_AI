"""Shared idempotency on Redis: the SQLite store's claim/lease semantics for
replicas on different hosts (chat contract §11)."""

from __future__ import annotations

import fakeredis
import pytest

from app.deps import get_chat_store
from app.main import app
from app.state import build_app_state
from src import briefing_idempotency
from src.briefing_idempotency import ChatIdempotencyStore, IdempotencyStoreUnavailable, RedisIdempotencyStore
from src.config import settings

from .fakes import ScriptedLLM
from .test_ai_chat import Service, _request, _turn
from .test_ai_chat_transport import SSE

KEY = "6ab750484438958c8b717d1e:chat-turn-1"


@pytest.fixture
def server():
    return fakeredis.FakeServer()


def _replica(server, *, lease: float = 45.0, ttl: float = 3600.0) -> RedisIdempotencyStore:
    """One AI Backend replica: its own connection to the shared Redis."""
    return RedisIdempotencyStore(fakeredis.FakeRedis(server=server, decode_responses=True), "chat", lease_seconds=lease, ttl_seconds=ttl)


def test_replicas_share_claims_and_results(server):
    a, b = _replica(server), _replica(server)

    assert a.claim(KEY, "fp", "owner-a").state == "CLAIMED"
    assert b.claim(KEY, "fp", "owner-b").state == "BUSY"  # concurrent duplicate waits
    assert b.claim(KEY, "other", "owner-b").state == "CONFLICT"
    assert a.complete(KEY, "owner-a", {"reply": "first"}) == {"reply": "first"}

    replay = b.claim(KEY, "fp", "owner-b")
    assert replay.state == "DONE" and replay.response == {"reply": "first"}
    assert b.claim(KEY, "other", "owner-b").state == "CONFLICT"
    # A late second attempt gets the first stored response, never its own.
    assert b.complete(KEY, "owner-b", {"reply": "second"}) == {"reply": "first"}


def test_only_the_owner_releases_and_a_retry_can_then_run(server):
    a, b = _replica(server), _replica(server)
    a.claim(KEY, "fp", "owner-a")

    b.release(KEY, "owner-b")
    assert b.claim(KEY, "fp", "owner-b").state == "BUSY"
    a.release(KEY, "owner-a")
    assert b.claim(KEY, "fp", "owner-b").state == "CLAIMED"


def test_a_crashed_attempts_lease_expires(server, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(briefing_idempotency.time, "time", lambda: now[0])
    a, b = _replica(server, lease=45.0), _replica(server, lease=45.0)

    assert a.claim(KEY, "fp", "owner-a").state == "CLAIMED"
    now[0] += 30
    assert b.claim(KEY, "fp", "owner-b").state == "BUSY"
    now[0] += 30  # owner-a never completed or released
    assert b.claim(KEY, "fp", "owner-b").state == "CLAIMED"


def test_keys_are_prefixed_and_expire(server):
    store = _replica(server, ttl=3600.0)
    store.claim(KEY, "fp", "owner")
    store.complete(KEY, "owner", {"ok": True})

    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    assert client.keys("*") == [f"{settings.redis_key_prefix}chat:{KEY}"]
    assert 0 < client.pttl(f"{settings.redis_key_prefix}chat:{KEY}") <= 3_600_000


def test_redis_errors_are_reported_as_store_unavailable(server):
    store = _replica(server)
    server.connected = False

    with pytest.raises(IdempotencyStoreUnavailable):
        store.claim(KEY, "fp", "owner")
    with pytest.raises(IdempotencyStoreUnavailable):
        store.complete(KEY, "owner", {"ok": True})
    store.release(KEY, "owner")  # best effort: never raises


def test_redis_url_selects_the_shared_store(monkeypatch):
    monkeypatch.setattr(settings, "redis_url", "redis://redis.internal:6379/0")
    state = build_app_state()
    assert isinstance(state.chat_store, RedisIdempotencyStore)
    assert isinstance(state.briefing_store, RedisIdempotencyStore)

    monkeypatch.setattr(settings, "redis_url", None)
    assert isinstance(build_app_state().chat_store, ChatIdempotencyStore)


# ---------------------------------------------------------------------------
# The chat route on the shared store
# ---------------------------------------------------------------------------


@pytest.fixture
def service(monkeypatch, tmp_path, server):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    svc = Service(tmp_path)
    svc.server = server
    app.dependency_overrides[get_chat_store] = lambda: _replica(server)  # a fresh replica per request
    yield svc
    app.dependency_overrides.clear()


def test_a_replay_on_another_replica_returns_the_stored_turn(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Good morning to you.")])
    first = service.post(_request("Good morning"))
    replay = service.post(_request("Good morning"))

    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()
    assert len(service.llm.calls) == 1

    conflict = service.post(_request("Something else"))
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize("headers", [None, SSE])
def test_an_unreachable_store_is_a_bounded_retryable_error_before_any_stream(service, headers):
    service.server.connected = False

    response = service.post(_request("Good morning"), headers=headers)

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"code": "IDEMPOTENCY_UNAVAILABLE", "message": "The chat turn could not be recorded. Retry the request.", "retryable": True}
    assert service.llm.calls == []


def test_a_store_failure_after_the_stream_started_is_one_error_event(service):
    from .conftest import sse_events

    class LosesRedisBeforeSaving(RedisIdempotencyStore):
        def complete(self, key, owner, response):
            service.server.connected = False
            return super().complete(key, owner, response)

    app.dependency_overrides[get_chat_store] = lambda: LosesRedisBeforeSaving(
        fakeredis.FakeRedis(server=service.server, decode_responses=True), "chat", lease_seconds=45, ttl_seconds=3600
    )
    service.llm = ScriptedLLM([_turn()])

    response = service.post(_request("Good morning"), headers=SSE)

    events = sse_events(response.text)
    assert response.status_code == 200
    assert [name for name, _ in events].count("error") == 1 and "result" not in [name for name, _ in events]
    assert events[-1] == ("error", {"code": "IDEMPOTENCY_UNAVAILABLE", "message": "The chat turn could not be recorded. Retry the request.",
                                    "retryable": True, "detail": "The chat turn could not be recorded. Retry the request."})
