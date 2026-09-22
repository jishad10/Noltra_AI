"""Idempotency for `POST /api/v1/ai/briefings/generate` (Chief of Staff contract §7).

One record per `organizationId + idempotencyKey`:

    {"hash": <canonical input hash>, "state": "PENDING" | "DONE", "token": ..., "response": {...}}

- same key + same hash + DONE      -> replay the stored response
- same key + different hash        -> 409 (in either state)
- same key + same hash + PENDING   -> wait for the in-flight twin, then replay (or 503)

Two interchangeable stores:

- `FileBriefingStore` keeps DONE records in a JSON file and PENDING claims in process
  memory. Correct only for a single AI Backend instance (the same limitation as the
  analyze-source cache and the agent catalog).
- `RedisBriefingStore` keeps both in a Redis instance shared by every replica. The
  claim is an atomic `SET NX EX`, so two replicas can never generate the same key
  twice, and a crashed generation's claim expires on its own.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Protocol

from .config import settings

PENDING = "PENDING"
DONE = "DONE"


def canonical_hash(value: Any) -> str:
    """SHA-256 over sorted-key, whitespace-free JSON: key order and formatting in the
    request never change the hash, any value change does."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def new_token() -> str:
    return uuid.uuid4().hex


class BriefingStore(Protocol):
    async def get(self, key: str) -> dict[str, Any] | None: ...

    async def claim(self, key: str, input_hash: str, token: str) -> bool: ...

    async def complete(self, key: str, input_hash: str, token: str, response: dict[str, Any]) -> None: ...

    async def release(self, key: str, token: str) -> None: ...


class FileBriefingStore:
    def __init__(self, path: str | Path | None = None, *, ttl_seconds: float | None = None, inflight_ttl_seconds: float | None = None) -> None:
        self._path = Path(path or settings.briefing_idempotency_path)
        self._ttl = ttl_seconds if ttl_seconds is not None else settings.briefing_idempotency_ttl_seconds
        self._inflight_ttl = inflight_ttl_seconds if inflight_ttl_seconds is not None else settings.briefing_inflight_ttl_seconds
        self._lock = threading.Lock()
        self._done: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if isinstance(entries, dict):
            self._done = {k: v for k, v in entries.items() if isinstance(v, dict) and v.get("state") == DONE}

    def _save_locked(self) -> None:
        cutoff = time.time() - self._ttl
        self._done = {k: v for k, v in self._done.items() if v.get("storedAt", 0) >= cutoff}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"entries": self._done}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    def _live_pending_locked(self, key: str) -> dict[str, Any] | None:
        record = self._pending.get(key)
        if record is not None and record["expiresAt"] < time.time():
            del self._pending[key]
            return None
        return record

    async def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            done = self._done.get(key)
            if done is not None and done.get("storedAt", 0) >= time.time() - self._ttl:
                return done
            return self._live_pending_locked(key)

    async def claim(self, key: str, input_hash: str, token: str) -> bool:
        with self._lock:
            if key in self._done or self._live_pending_locked(key) is not None:
                return False
            self._pending[key] = {"hash": input_hash, "state": PENDING, "token": token, "expiresAt": time.time() + self._inflight_ttl}
            return True

    async def complete(self, key: str, input_hash: str, token: str, response: dict[str, Any]) -> None:
        with self._lock:
            self._done[key] = {"hash": input_hash, "state": DONE, "response": response, "storedAt": time.time()}
            if self._pending.get(key, {}).get("token") == token:
                del self._pending[key]
            self._save_locked()

    async def release(self, key: str, token: str) -> None:
        with self._lock:
            if self._pending.get(key, {}).get("token") == token:
                del self._pending[key]


class RedisBriefingStore:
    """Shared store for multi-replica deployments. `client` is any `redis.asyncio`
    compatible client; by default one is created from `BRIEFING_IDEMPOTENCY_REDIS_URL`."""

    _PREFIX = "ai-backend:briefing-idempotency:"

    def __init__(self, url: str | None = None, *, client: Any = None, ttl_seconds: float | None = None, inflight_ttl_seconds: float | None = None) -> None:
        if client is None:
            url = url or settings.briefing_idempotency_redis_url
            if not url:
                raise RuntimeError("BRIEFING_IDEMPOTENCY_REDIS_URL is required when BRIEFING_IDEMPOTENCY_BACKEND=redis.")
            try:
                import redis.asyncio as redis_asyncio
            except ImportError as exc:  # pragma: no cover - depends on the optional extra
                raise RuntimeError("Install the optional 'redis' extra to use BRIEFING_IDEMPOTENCY_BACKEND=redis.") from exc
            client = redis_asyncio.from_url(url, decode_responses=True)
        self._redis = client
        self._ttl = int(ttl_seconds if ttl_seconds is not None else settings.briefing_idempotency_ttl_seconds)
        self._inflight_ttl = max(1, int(inflight_ttl_seconds if inflight_ttl_seconds is not None else settings.briefing_inflight_ttl_seconds))

    def _key(self, key: str) -> str:
        # Hash the caller's key so arbitrary characters/lengths are safe as Redis keys.
        return self._PREFIX + hashlib.sha256(key.encode("utf-8")).hexdigest()

    async def get(self, key: str) -> dict[str, Any] | None:
        raw = await self._redis.get(self._key(key))
        if raw is None:
            return None
        try:
            record = json.loads(raw)
        except ValueError:
            return None
        return record if isinstance(record, dict) else None

    async def claim(self, key: str, input_hash: str, token: str) -> bool:
        record = json.dumps({"hash": input_hash, "state": PENDING, "token": token})
        return bool(await self._redis.set(self._key(key), record, nx=True, ex=self._inflight_ttl))

    async def complete(self, key: str, input_hash: str, token: str, response: dict[str, Any]) -> None:
        record = json.dumps({"hash": input_hash, "state": DONE, "response": response}, ensure_ascii=False)
        await self._redis.set(self._key(key), record, ex=self._ttl)

    async def release(self, key: str, token: str) -> None:
        # GET-then-DEL: the window only matters if our claim already expired and a
        # twin re-claimed it in between; the twin then simply regenerates.
        current = await self.get(key)
        if current is not None and current.get("state") == PENDING and current.get("token") == token:
            await self._redis.delete(self._key(key))


def build_briefing_store() -> BriefingStore:
    backend = (settings.briefing_idempotency_backend or "file").strip().lower()
    if backend == "redis":
        return RedisBriefingStore()
    if backend == "file":
        return FileBriefingStore()
    raise RuntimeError(f"Unknown BRIEFING_IDEMPOTENCY_BACKEND {backend!r}; use 'file' or 'redis'.")


async def wait_for_record(store: BriefingStore, key: str, *, timeout: float, interval: float = 0.25) -> dict[str, Any] | None:
    """Poll until the key is DONE, gone, or `timeout` elapses; returns the last record."""
    deadline = time.monotonic() + timeout
    record = await store.get(key)
    while record is not None and record.get("state") == PENDING and time.monotonic() < deadline:
        await asyncio.sleep(interval)
        record = await store.get(key)
    return record
