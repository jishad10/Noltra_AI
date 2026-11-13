"""Durable idempotency for executive briefings (Executive Briefing handoff §6).

Backed by SQLite on the persistent data volume, so it survives restarts and is
shared by every worker process and container that mounts that volume.
Concurrency is handled by a claim/lease row rather than an in-process lock:

- the first request for a key claims it (`PENDING`, with a lease) and generates;
- a concurrent duplicate sees `BUSY` and waits for the stored result;
- the first completed response is stored and every later request for the key
  receives it unchanged, so duplicates never diverge;
- the same key with a different input fingerprint is a `CONFLICT` (HTTP 409);
- a failed attempt releases its claim, and a crashed one's lease expires, so a
  retry can generate again.

SQLite locking needs a local filesystem, so it is shared only by processes on
one host. With `REDIS_URL` set, `RedisIdempotencyStore` (below) gives replicas on
different hosts the same behaviour.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .config import settings

logger = logging.getLogger(__name__)

ClaimState = Literal["CLAIMED", "DONE", "BUSY", "CONFLICT"]


class IdempotencyStoreUnavailable(RuntimeError):
    """The shared store cannot be reached. Retryable: nothing was generated."""


@dataclass(frozen=True)
class Claim:
    state: ClaimState
    response: dict[str, Any] | None = None


class BriefingIdempotencyStore:
    _table = "briefing_idempotency"

    def __init__(self, path: str | Path | None = None, *, lease_seconds: float | None = None, ttl_seconds: float | None = None) -> None:
        self._path = Path(path or settings.briefing_idempotency_db_path)
        self._lease_seconds = lease_seconds if lease_seconds is not None else settings.briefing_lease_seconds
        self._ttl_seconds = ttl_seconds if ttl_seconds is not None else settings.briefing_idempotency_ttl_seconds
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS {self._table} (
                    key TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response TEXT,
                    owner TEXT,
                    lease_expires_at REAL,
                    created_at REAL NOT NULL
                )"""
            )

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None: transactions are explicit (BEGIN IMMEDIATE takes the
        # write lock up front, so check-then-write is atomic across processes).
        return _Connection(sqlite3.connect(self._path, timeout=30, isolation_level=None))

    def claim(self, key: str, fingerprint: str, owner: str) -> Claim:
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT fingerprint, status, response, lease_expires_at FROM {self._table} WHERE key = ?", (key,)
            ).fetchone()
            lease_expired = row is not None and row[1] == "PENDING" and row[0] == fingerprint and (row[3] or 0) < now
            if row is None or lease_expired:
                conn.execute(f"DELETE FROM {self._table} WHERE created_at < ? AND status = 'DONE'", (now - self._ttl_seconds,))
                conn.execute(
                    f"INSERT OR REPLACE INTO {self._table} (key, fingerprint, status, response, owner, lease_expires_at, created_at) "
                    "VALUES (?, ?, 'PENDING', NULL, ?, ?, ?)",
                    (key, fingerprint, owner, now + self._lease_seconds, now),
                )
                return Claim("CLAIMED")
            stored_fingerprint, status, response, _ = row
            if stored_fingerprint != fingerprint:
                return Claim("CONFLICT")
            if status == "DONE":
                return Claim("DONE", json.loads(response))
            return Claim("BUSY")

    def complete(self, key: str, owner: str, response: dict[str, Any]) -> dict[str, Any]:
        """Store `response` unless another attempt already completed; return the
        stored response either way so every duplicate returns the same body."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"SELECT status, response FROM {self._table} WHERE key = ?", (key,)).fetchone()
            if row is not None and row[0] == "DONE":
                return json.loads(row[1])
            conn.execute(
                f"UPDATE {self._table} SET status = 'DONE', response = ?, owner = ?, lease_expires_at = NULL WHERE key = ?",
                (json.dumps(response, ensure_ascii=False, separators=(",", ":")), owner, key),
            )
            return response

    def release(self, key: str, owner: str) -> None:
        with self._connect() as conn:
            conn.execute(f"DELETE FROM {self._table} WHERE key = ? AND owner = ? AND status = 'PENDING'", (key, owner))


class ChatIdempotencyStore(BriefingIdempotencyStore):
    """The same claim/lease store for AI chat turns (chat contract §10), in its
    own table and database file."""

    _table = "chat_idempotency"

    def __init__(self, path: str | Path | None = None, *, lease_seconds: float | None = None, ttl_seconds: float | None = None) -> None:
        super().__init__(
            path or settings.chat_idempotency_db_path,
            lease_seconds=lease_seconds if lease_seconds is not None else settings.chat_lease_seconds,
            ttl_seconds=ttl_seconds if ttl_seconds is not None else settings.chat_idempotency_ttl_seconds,
        )


class _Connection:
    """Context manager that commits on success, rolls back on error, and always closes."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self._conn.close()


# ---------------------------------------------------------------------------
# Redis: the same claim/lease semantics, shared by replicas on different hosts
# ---------------------------------------------------------------------------

# Each key is one hash {fingerprint, status, response, owner, lease}. Every
# check-then-write runs inside one Lua script, so it is atomic across replicas.
_CLAIM = """
local h = redis.call('HMGET', KEYS[1], 'fingerprint', 'status', 'response', 'lease')
local now = tonumber(ARGV[3])
if not h[1] or (h[2] == 'PENDING' and h[1] == ARGV[1] and (tonumber(h[4]) or 0) < now) then
  redis.call('DEL', KEYS[1])
  redis.call('HSET', KEYS[1], 'fingerprint', ARGV[1], 'status', 'PENDING', 'owner', ARGV[2], 'lease', tostring(now + tonumber(ARGV[4])))
  redis.call('PEXPIRE', KEYS[1], ARGV[5])
  return {'CLAIMED'}
end
if h[1] ~= ARGV[1] then return {'CONFLICT'} end
if h[2] == 'DONE' then return {'DONE', h[3]} end
return {'BUSY'}
"""

_COMPLETE = """
local h = redis.call('HMGET', KEYS[1], 'status', 'response')
if h[1] == 'DONE' then return h[2] end
if not h[1] then return ARGV[2] end
redis.call('HSET', KEYS[1], 'status', 'DONE', 'response', ARGV[2], 'owner', ARGV[1])
redis.call('HDEL', KEYS[1], 'lease')
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return ARGV[2]
"""

_RELEASE = """
local h = redis.call('HMGET', KEYS[1], 'owner', 'status')
if h[1] == ARGV[1] and h[2] == 'PENDING' then redis.call('DEL', KEYS[1]) end
return 0
"""


class RedisIdempotencyStore:
    """`BriefingIdempotencyStore` semantics on Redis, for replicas on different
    hosts (SQLite only shares state between processes on one host). Selected by
    `REDIS_URL`; Main Backend's Redis can be reused - every key is prefixed."""

    def __init__(self, client: Any, namespace: str, *, lease_seconds: float, ttl_seconds: float) -> None:
        self._redis = client
        self._prefix = f"{settings.redis_key_prefix}{namespace}:"
        self._lease_ms = int(lease_seconds * 1000)
        self._ttl_ms = int(ttl_seconds * 1000)
        self._claim = client.register_script(_CLAIM)
        self._complete = client.register_script(_COMPLETE)
        self._release = client.register_script(_RELEASE)

    @classmethod
    def from_url(cls, url: str, namespace: str, **kwargs: float) -> "RedisIdempotencyStore":
        import redis

        client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=5, socket_connect_timeout=5, health_check_interval=30)
        return cls(client, namespace, **kwargs)

    def _run(self, script: Any, key: str, *args: Any) -> Any:
        from redis.exceptions import RedisError

        try:
            return script(keys=[self._prefix + key], args=list(args))
        except RedisError as exc:
            raise IdempotencyStoreUnavailable("The idempotency store is unavailable.") from exc

    def claim(self, key: str, fingerprint: str, owner: str) -> Claim:
        result = self._run(self._claim, key, fingerprint, owner, int(time.time() * 1000), self._lease_ms, self._ttl_ms)
        if result[0] == "DONE":
            return Claim("DONE", json.loads(result[1]))
        return Claim(result[0])

    def complete(self, key: str, owner: str, response: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
        return json.loads(self._run(self._complete, key, owner, body, self._ttl_ms))

    def release(self, key: str, owner: str) -> None:
        """Best effort: if Redis is unreachable the lease simply expires."""
        try:
            self._run(self._release, key, owner)
        except IdempotencyStoreUnavailable:
            logger.warning("Could not release an idempotency claim; its lease will expire.")
