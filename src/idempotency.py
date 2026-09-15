"""Response cache for analyze-source idempotency (integration contract §10).

Main Backend stores each proposal as `requestId:actionId` and treats the same
identity with different content as a conflict. An LLM does not reproduce its
output exactly, so a queue retry (for example after Main Backend's HTTP timeout
fired while this service was still finishing) must get the *same* response back,
not a second, slightly different analysis. The first successful response for an
idempotency key is stored and replayed.

Like the agent catalog, this is a single JSON file - correct for one AI Backend
instance. Multiple replicas need a shared store behind the same interface.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

from .config import settings


class ResponseCache:
    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_entries: int | None = None,
        ttl_seconds: float | None = None,
        enabled: bool | None = None,
    ) -> None:
        self._path = Path(path or settings.analysis_cache_path)
        self._max_entries = max_entries if max_entries is not None else settings.analysis_cache_max_entries
        self._ttl_seconds = ttl_seconds if ttl_seconds is not None else settings.analysis_cache_ttl_seconds
        self._enabled = settings.analysis_cache_enabled if enabled is None else enabled
        self._lock = threading.Lock()
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._entries: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self._enabled or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # a corrupt cache only costs a re-analysis; never fail startup
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if isinstance(entries, dict):
            self._entries = {key: value for key, value in entries.items() if isinstance(value, dict)}

    def _prune_locked(self) -> None:
        cutoff = time.time() - self._ttl_seconds
        self._entries = {key: value for key, value in self._entries.items() if value.get("storedAt", 0) >= cutoff}
        overflow = len(self._entries) - self._max_entries
        if overflow > 0:
            for key in list(self._entries)[:overflow]:  # insertion order = oldest first
                del self._entries[key]

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps({"entries": self._entries}, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(self._path)

    def lock(self, key: str) -> asyncio.Lock:
        """Serializes concurrent requests for one key so a retry that arrives while
        the first attempt is still running waits for, then replays, its result."""
        with self._lock:
            return self._key_locks.setdefault(key, asyncio.Lock())

    def get(self, key: str) -> dict[str, Any] | None:
        if not self._enabled:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.get("storedAt", 0) < time.time() - self._ttl_seconds:
                return None
            response = entry.get("response")
            return response if isinstance(response, dict) else None

    def put(self, key: str, response: dict[str, Any]) -> None:
        if not self._enabled:
            return
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = {"storedAt": time.time(), "response": response}
            self._prune_locked()
            self._save_locked()
            self._key_locks.pop(key, None)
