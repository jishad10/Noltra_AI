"""Durable local read model of the Main Backend agent catalog (MVP API contract §0).

Ownership model: the Main Backend `agents` collection is the source of truth; this
store is a synchronized copy the AI Backend orchestrator reads from when it picks
`proposedByAgent` for a proposed action. It is kept on disk (a single JSON file) so
agent identities survive a process restart without requiring a database for this
MVP - process memory alone would silently drop every agent assignment on deploy.

Two ways this store gets populated:
  - bootstrap/reconciliation (§0.1): a full paginated read of the Main Backend
    catalog, applied via `reconcile()`.
  - incremental events (§0.2): one AGENT_UPSERTED/AGENT_DISABLED/AGENT_ACTIVATED
    event at a time, applied via `apply_event()`.

Both paths funnel through the same idempotent, version-checked upsert, so it does
not matter which one observes a change first.

Scope note: a single JSON file is only correct for a single AI Backend instance.
If this service is ever run as multiple replicas (or on an ephemeral filesystem),
replace this with a shared, durable store (Postgres/Mongo table, Redis) behind the
same `AgentCatalogStore` interface - `reconcile()`, `apply_event()`,
`get_active_agent()` - so every instance routes against the same catalog version.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import settings

_MAX_REMEMBERED_EVENT_IDS = 2000


class AgentCatalogError(RuntimeError):
    """Raised when the Main Backend agent catalog cannot be reached or parsed.

    Callers must treat this as non-fatal: a temporary Main Backend outage, or the
    catalog endpoint simply not being implemented yet, must never crash this
    service or block the routes that depend on it.
    """


@dataclass
class AgentCatalogEntry:
    id: str
    # None means "not scoped to one organization": the confirmed live contract
    # of GET {main_backend_agent_catalog_path} (§0.1) returns agent rows with no
    # organizationId field and takes no org filter, so every bootstrapped agent
    # is available to any organization. Incremental events (§0.2) do carry a
    # real organizationId and keep that entry scoped to it as before.
    organization_id: str | None
    name: str
    type: str
    status: str
    version: int
    image_url: str | None = None
    updated_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


class AgentCatalogStore:
    """Thread-safe, JSON-file-backed catalog of Main Backend agent identities."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path or settings.agent_catalog_store_path)
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], AgentCatalogEntry] = {}
        self._processed_event_ids: set[str] = set()
        self._load()
        # True unless something explicitly marks it False. A deployment that never
        # enables bootstrap (relying on incremental events alone) is "ready" from
        # the start; one that does enable it flips this False until the first
        # bootstrap succeeds, so routes can refuse to serve a misleadingly-empty
        # `actions: []` before existing agents have ever been synchronized.
        self.ready: bool = True

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # a corrupt/partial file must not crash startup - start empty
        for item in raw.get("agents", []):
            try:
                entry = AgentCatalogEntry(**item)
            except TypeError:
                continue  # drop a malformed record rather than fail the whole load
            self._entries[(entry.organization_id, entry.id)] = entry
        self._processed_event_ids = set(raw.get("processedEventIds", []))

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "agents": [entry.to_json() for entry in self._entries.values()],
            # Bounded so this file can't grow forever off of retried webhook events.
            "processedEventIds": sorted(self._processed_event_ids)[-_MAX_REMEMBERED_EVENT_IDS:],
        }
        tmp_path = self._path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(self._path)  # atomic on both POSIX and Windows

    def _upsert_locked(self, entry: AgentCatalogEntry) -> bool:
        key = (entry.organization_id, entry.id)
        existing = self._entries.get(key)
        if existing is not None and entry.version <= existing.version:
            return False  # stale or duplicate delivery - idempotent no-op
        self._entries[key] = entry
        return True

    def apply_event(self, event_id: str, entry: AgentCatalogEntry) -> bool:
        """Apply one incremental agent event (§0.2).

        Always idempotent: a retried `event_id`, or an event whose agent `version`
        is not newer than what's already applied, is accepted with no change so a
        Main Backend retry is always safe to resend.
        """
        with self._lock:
            if event_id in self._processed_event_ids:
                return False
            applied = self._upsert_locked(entry)
            self._processed_event_ids.add(event_id)
            self._save_locked()
            return applied

    def reconcile(self, items: list[AgentCatalogEntry]) -> None:
        """Apply a full bootstrap/reconciliation page set (§0.1).

        Only call this after every page of a listing has been read successfully -
        never on a partial or failed page request, so a mid-sync failure can't mark
        an agent stale that is actually still current.
        """
        with self._lock:
            for entry in items:
                self._upsert_locked(entry)
            self._save_locked()

    def get_active_agent(self, organization_id: str, agent_type: str) -> AgentCatalogEntry | None:
        """The best-matching ACTIVE agent of `agent_type` for this organization.

        An entry with `organization_id is None` (unscoped, from bootstrap) matches
        every organization; see the field comment on `AgentCatalogEntry`.
        """
        with self._lock:
            for entry in self._entries.values():
                if entry.organization_id in (None, organization_id) and entry.status == "ACTIVE" and entry.type == agent_type:
                    return entry
        return None

    def get_any_active_agent(self, organization_id: str) -> AgentCatalogEntry | None:
        with self._lock:
            for entry in self._entries.values():
                if entry.organization_id in (None, organization_id) and entry.status == "ACTIVE":
                    return entry
        return None

    def all_for_organization(self, organization_id: str) -> list[AgentCatalogEntry]:
        with self._lock:
            return [entry for entry in self._entries.values() if entry.organization_id in (None, organization_id)]


def _entry_from_bootstrap_item(item: dict[str, Any]) -> AgentCatalogEntry | None:
    try:
        raw_org_id = item.get("organizationId")
        return AgentCatalogEntry(
            id=str(item["id"]),
            # Confirmed live: the catalog endpoint's rows carry no organizationId
            # (and it takes no org filter), so a missing value here means
            # "unscoped", not a malformed row - do not drop the row for it.
            organization_id=str(raw_org_id) if raw_org_id is not None else None,
            name=str(item["name"]),
            type=str(item["type"]),
            status=str(item.get("status", "ACTIVE")),
            version=int(item.get("version", 1)),
            image_url=item.get("imageUrl"),
            updated_at=item.get("updatedAt"),
        )
    except (KeyError, TypeError, ValueError):
        return None  # a malformed catalog row is dropped, not fatal to the whole page


async def fetch_and_reconcile(store: AgentCatalogStore, *, client: httpx.AsyncClient | None = None) -> int:
    """Bootstrap/reconcile from `GET {backend_api_url}{main_backend_agent_catalog_path}` (§0.1).

    Pages through `nextCursor` until it is null, then reconciles the store in one
    shot. Raises `AgentCatalogError` on any failure; callers must treat that as
    non-fatal since Main Backend may not have shipped this endpoint yet. Returns
    the number of catalog rows fetched.
    """
    if not settings.ai_actions_shared_secret:
        raise AgentCatalogError("AI_ACTIONS_SHARED_SECRET is not configured.")

    headers = {"x-ai-actions-secret": settings.ai_actions_shared_secret, "Accept": "application/json"}
    url = f"{settings.backend_api_url.rstrip('/')}{settings.main_backend_agent_catalog_path}"
    cursor: str | None = None
    fetched: list[AgentCatalogEntry] = []

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=settings.ai_service_timeout_seconds)
    try:
        while True:
            params: dict[str, Any] = {"limit": settings.agent_catalog_bootstrap_limit}
            if cursor:
                params["cursor"] = cursor
            try:
                response = await http_client.get(url, headers=headers, params=params)
                response.raise_for_status()
                body = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise AgentCatalogError(f"Could not read the Main Backend agent catalog: {exc}") from exc

            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise AgentCatalogError("Main Backend returned an invalid agent catalog page.")

            for item in data["items"]:
                if isinstance(item, dict):
                    entry = _entry_from_bootstrap_item(item)
                    if entry is not None:
                        fetched.append(entry)

            cursor = data.get("nextCursor")
            if not cursor:
                break
    finally:
        if owns_client:
            await http_client.aclose()

    store.reconcile(fetched)
    return len(fetched)
