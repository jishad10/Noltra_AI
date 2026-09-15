"""Durable local read model of the Main Backend agent catalog (integration contract §5).

Ownership model: the Main Backend `agents` collection is the source of truth; this
store is a synchronized copy the analyzer reads from when it picks `proposedByAgent`
for a proposed action. It is kept on disk (a single JSON file) so agent identities
survive a process restart without requiring a database for this MVP.

Two ways this store gets populated:
  - bootstrap/reconciliation (§5.1): a full paginated read of
    `GET /api/v1/ai-internal/agents`, applied via `reconcile()`.
  - incremental events (§5.2): one AGENT_UPSERTED/AGENT_DISABLED/AGENT_ACTIVATED
    event at a time, applied via `apply_event()`.

Both paths funnel through the same idempotent, version-checked upsert keyed by the
Main Backend agent id, so it does not matter which one observes a change first.
Neither the catalog rows nor the events carry an organization id: agents are one
global catalog.

Scope note: a single JSON file is only correct for a single AI Backend instance.
If this service is ever run as multiple replicas (or on an ephemeral filesystem),
replace this with a shared, durable store behind the same `AgentCatalogStore`
interface so every instance routes against the same catalog version.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .config import settings

_MAX_REMEMBERED_EVENT_IDS = 2000

AGENT_TYPES = frozenset({"SALES", "OPERATIONS", "SUPPORT", "MARKETING", "STRATEGY", "CHIEF_OF_STAFF", "DESIGN", "CUSTOM"})
# When no ACTIVE agent of the requested type exists, these are tried next, in order,
# before any remaining ACTIVE agent.
_FALLBACK_TYPES = ("CHIEF_OF_STAFF", "OPERATIONS")


class AgentCatalogError(RuntimeError):
    """Raised when the Main Backend agent catalog cannot be reached or parsed."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class AgentCatalogEntry:
    id: str
    # Neither §5.1 rows nor §5.2 events carry an organization id. `None` means the
    # agent is available to every organization; a value is kept only for entries
    # persisted by older builds that scoped agents per organization.
    organization_id: str | None
    name: str
    type: str
    status: str
    version: int
    image_url: str | None = None
    updated_at: str | None = None
    # True when the agent was absent from the last *complete* reconciliation:
    # retained for history, excluded from routing until it is seen again.
    stale: bool = False
    synced_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def routable(self) -> bool:
        return self.status == "ACTIVE" and not self.stale and self.type in AGENT_TYPES


class AgentCatalogStore:
    """Thread-safe, JSON-file-backed catalog of Main Backend agent identities."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path or settings.agent_catalog_store_path)
        self._lock = threading.Lock()
        self._entries: dict[str, AgentCatalogEntry] = {}
        # Insertion-ordered so trimming drops the oldest ids, not arbitrary ones.
        self._processed_event_ids: dict[str, None] = {}
        self.last_reconciled_at: str | None = None
        self._load()
        # The app lifespan sets this False while a first bootstrap is outstanding,
        # so analyze-source can answer a retryable 503 instead of an empty result.
        self.ready: bool = True

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # a corrupt/partial file must not crash startup - start empty
        known = {f.name for f in fields(AgentCatalogEntry)}
        for item in raw.get("agents", []):
            try:
                entry = AgentCatalogEntry(**{key: value for key, value in item.items() if key in known})
            except TypeError:
                continue  # drop a malformed record rather than fail the whole load
            existing = self._entries.get(entry.id)
            if existing is None or entry.version > existing.version:
                self._entries[entry.id] = entry
        self._processed_event_ids = dict.fromkeys(raw.get("processedEventIds", []))
        self.last_reconciled_at = raw.get("lastReconciledAt")

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        event_ids = list(self._processed_event_ids)[-_MAX_REMEMBERED_EVENT_IDS:]
        self._processed_event_ids = dict.fromkeys(event_ids)
        payload = {
            "agents": [entry.to_json() for entry in self._entries.values()],
            "processedEventIds": event_ids,
            "lastReconciledAt": self.last_reconciled_at,
        }
        tmp_path = self._path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(self._path)  # atomic on both POSIX and Windows

    def _upsert_locked(self, entry: AgentCatalogEntry) -> bool:
        existing = self._entries.get(entry.id)
        if existing is not None and entry.version <= existing.version:
            return False  # stale or duplicate delivery - idempotent no-op
        entry.stale = False
        entry.synced_at = _now_iso()
        self._entries[entry.id] = entry
        return True

    def apply_event(self, event_id: str, entry: AgentCatalogEntry) -> bool:
        """Apply one incremental agent event (§5.2). A retried `event_id`, or an
        agent `version` not newer than the stored one, is a successful no-op."""
        with self._lock:
            if event_id in self._processed_event_ids:
                return False
            applied = self._upsert_locked(entry)
            self._processed_event_ids[event_id] = None
            self._save_locked()
            return applied

    def reconcile(self, items: list[AgentCatalogEntry], *, started_at: str | None = None) -> None:
        """Apply a *complete* reconciliation (§5.1) - every page read successfully.

        An agent missing from the listing is marked stale, unless an incremental
        event updated it after this reconciliation started (it may simply be newer
        than the pages that were read)."""
        seen = {entry.id for entry in items}
        with self._lock:
            for entry in items:
                if not self._upsert_locked(entry):
                    self._entries[entry.id].stale = False
            for entry in self._entries.values():
                if entry.id not in seen and not (started_at and entry.synced_at and entry.synced_at >= started_at):
                    entry.stale = True
            self.last_reconciled_at = _now_iso()
            self._save_locked()
        self.ready = True

    def select_agent(self, organization_id: str | None, agent_type: str | None) -> AgentCatalogEntry | None:
        """Deterministic ACTIVE agent choice for a new proposal: the requested type,
        then CHIEF_OF_STAFF, then OPERATIONS, then any routable agent. Ties are
        broken by id so a retried analysis attributes actions identically."""
        with self._lock:
            candidates = sorted(
                (e for e in self._entries.values() if e.routable and e.organization_id in (None, organization_id)),
                key=lambda e: e.id,
            )
        for wanted in (agent_type, *_FALLBACK_TYPES):
            match = next((e for e in candidates if e.type == wanted), None)
            if match is not None:
                return match
        return candidates[0] if candidates else None

    def get_active_agent(self, organization_id: str | None, agent_type: str) -> AgentCatalogEntry | None:
        with self._lock:
            matches = sorted(
                (e for e in self._entries.values() if e.routable and e.type == agent_type and e.organization_id in (None, organization_id)),
                key=lambda e: e.id,
            )
        return matches[0] if matches else None

    def get_any_active_agent(self, organization_id: str | None) -> AgentCatalogEntry | None:
        return self.select_agent(organization_id, None)

    def all_for_organization(self, organization_id: str | None) -> list[AgentCatalogEntry]:
        with self._lock:
            return [entry for entry in self._entries.values() if entry.organization_id in (None, organization_id)]


def _entry_from_bootstrap_item(item: dict[str, Any]) -> AgentCatalogEntry | None:
    try:
        raw_org_id = item.get("organizationId")
        return AgentCatalogEntry(
            id=str(item["id"]),
            organization_id=str(raw_org_id) if raw_org_id is not None else None,
            name=str(item["name"]),
            type=str(item["type"]).upper(),
            status=str(item.get("status", "ACTIVE")).upper(),
            version=int(item.get("version", 1)),
            image_url=item.get("imageUrl"),
            updated_at=item.get("updatedAt"),
        )
    except (KeyError, TypeError, ValueError):
        return None  # a malformed catalog row is dropped, not fatal to the whole page


async def fetch_and_reconcile(store: AgentCatalogStore, *, client: httpx.AsyncClient | None = None) -> int:
    """Bootstrap/reconcile from `GET {backend_api_url}{main_backend_agent_catalog_path}`.

    Reads `data.items` and follows `data.nextCursor` until it is null, then
    reconciles the store in one shot. Raises `AgentCatalogError` on any failure,
    in which case nothing is marked stale. Returns the number of rows fetched.
    """
    if not settings.ai_actions_shared_secret:
        raise AgentCatalogError("AI_ACTIONS_SHARED_SECRET is not configured.")

    headers = {"x-ai-actions-secret": settings.ai_actions_shared_secret, "Accept": "application/json"}
    url = f"{settings.backend_api_url.rstrip('/')}{settings.main_backend_agent_catalog_path}"
    started_at = _now_iso()
    cursor: str | None = None
    fetched: list[AgentCatalogEntry] = []
    limit = max(1, min(100, settings.agent_catalog_bootstrap_limit))

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=settings.ai_service_timeout_seconds)
    try:
        while True:
            params: dict[str, Any] = {"limit": limit}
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

    store.reconcile(fetched, started_at=started_at)
    return len(fetched)
