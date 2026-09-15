from __future__ import annotations

import httpx
import pytest

from src.agent_catalog import AgentCatalogEntry, AgentCatalogError, AgentCatalogStore, fetch_and_reconcile
from src.config import settings


def test_apply_event_is_idempotent_on_a_retried_event_id(tmp_path):
    store = AgentCatalogStore(tmp_path / "catalog.json")
    entry = AgentCatalogEntry(id="agent-1", organization_id="org-1", name="Layla", type="OPERATIONS", status="ACTIVE", version=1)

    assert store.apply_event("event-1", entry) is True
    assert store.apply_event("event-1", entry) is False  # retried eventId - no-op, but caller still gets a clean return

    assert len(store.all_for_organization("org-1")) == 1


def test_apply_event_ignores_a_stale_or_equal_version(tmp_path):
    store = AgentCatalogStore(tmp_path / "catalog.json")
    store.apply_event("event-1", AgentCatalogEntry(id="agent-1", organization_id="org-1", name="Layla", type="OPERATIONS", status="ACTIVE", version=3))

    applied = store.apply_event(
        "event-2", AgentCatalogEntry(id="agent-1", organization_id="org-1", name="Layla (renamed)", type="OPERATIONS", status="ACTIVE", version=2)
    )

    assert applied is False
    assert store.get_active_agent("org-1", "OPERATIONS").name == "Layla"  # stale write did not overwrite


def test_store_persists_across_instances(tmp_path):
    path = tmp_path / "catalog.json"
    store = AgentCatalogStore(path)
    store.apply_event("event-1", AgentCatalogEntry(id="agent-1", organization_id="org-1", name="Layla", type="OPERATIONS", status="ACTIVE", version=1))

    reloaded = AgentCatalogStore(path)
    assert reloaded.get_active_agent("org-1", "OPERATIONS") is not None
    assert reloaded.apply_event("event-1", AgentCatalogEntry(id="agent-1", organization_id="org-1", name="Layla", type="OPERATIONS", status="ACTIVE", version=1)) is False


def test_disabled_agents_are_retained_but_excluded_from_routing(tmp_path):
    store = AgentCatalogStore(tmp_path / "catalog.json")
    store.reconcile([AgentCatalogEntry(id="agent-1", organization_id="org-1", name="Layla", type="OPERATIONS", status="DISABLED", version=1)])

    assert store.get_active_agent("org-1", "OPERATIONS") is None
    assert store.get_any_active_agent("org-1") is None
    assert len(store.all_for_organization("org-1")) == 1  # identity/history retained


@pytest.mark.asyncio
async def test_fetch_and_reconcile_pages_until_next_cursor_is_null(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    pages = {
        None: {
            "success": True,
            "data": {
                "items": [{"id": "agent-1", "organizationId": "org-1", "name": "Layla", "type": "OPERATIONS", "status": "ACTIVE", "version": 1}],
                "nextCursor": "page-2",
            },
        },
        "page-2": {
            "success": True,
            "data": {
                "items": [{"id": "agent-2", "organizationId": "org-1", "name": "Busy", "type": "OPERATIONS", "status": "ACTIVE", "version": 1}],
                "nextCursor": None,
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-ai-actions-secret"] == "gateway-secret"
        cursor = httpx.QueryParams(request.url.query.decode()).get("cursor")
        return httpx.Response(200, json=pages[cursor])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://backend.example")
    monkeypatch.setattr(settings, "backend_api_url", "https://backend.example")
    store = AgentCatalogStore(tmp_path / "catalog.json")

    count = await fetch_and_reconcile(store, client=client)
    await client.aclose()

    assert count == 2
    assert {e.id for e in store.all_for_organization("org-1")} == {"agent-1", "agent-2"}


@pytest.mark.asyncio
async def test_fetch_and_reconcile_accepts_rows_with_no_organization_id(monkeypatch, tmp_path):
    """Main Backend's live GET {main_backend_agent_catalog_path} contract (confirmed
    against the deployed Swagger doc) returns agent rows with no `organizationId`
    field at all and takes no org filter. A row missing that field must still be
    kept - as an org-unscoped entry - not silently dropped."""
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    page = {
        "success": True,
        "data": {
            "items": [
                {"id": "6aa51d709e98784ad5265269", "name": "Vizzy", "type": "OPERATIONS", "status": "ACTIVE", "version": 1},
            ],
            "nextCursor": None,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://backend.example")
    monkeypatch.setattr(settings, "backend_api_url", "https://backend.example")
    store = AgentCatalogStore(tmp_path / "catalog.json")

    count = await fetch_and_reconcile(store, client=client)
    await client.aclose()

    assert count == 1
    agent = store.get_active_agent("any-org-id", "OPERATIONS")
    assert agent is not None
    assert agent.id == "6aa51d709e98784ad5265269"
    assert agent.name == "Vizzy"


def _agent(agent_id: str, *, agent_type: str = "OPERATIONS", status: str = "ACTIVE", version: int = 1) -> AgentCatalogEntry:
    return AgentCatalogEntry(id=agent_id, organization_id=None, name=agent_id, type=agent_type, status=status, version=version)


def test_complete_reconciliation_marks_missing_agents_stale_until_seen_again(tmp_path):
    store = AgentCatalogStore(tmp_path / "catalog.json")
    store.reconcile([_agent("a"), _agent("b")])

    store.reconcile([_agent("b")])
    assert store.get_active_agent(None, "OPERATIONS").id == "b"
    assert {e.id: e.stale for e in store.all_for_organization(None)} == {"a": True, "b": False}

    store.reconcile([_agent("a"), _agent("b")])  # same version, seen again
    assert store.get_active_agent(None, "OPERATIONS").id == "a"


def test_an_event_applied_during_reconciliation_is_not_marked_stale(tmp_path):
    store = AgentCatalogStore(tmp_path / "catalog.json")
    started_at = "2026-01-01T00:00:00.000Z"
    store.apply_event("created-mid-sync", _agent("new-agent"))

    store.reconcile([], started_at=started_at)

    assert store.get_active_agent(None, "OPERATIONS").id == "new-agent"


def test_reconciliation_state_persists_across_restarts(tmp_path):
    path = tmp_path / "catalog.json"
    AgentCatalogStore(path).reconcile([_agent("a")])

    reloaded = AgentCatalogStore(path)

    assert reloaded.last_reconciled_at is not None
    assert reloaded.get_active_agent(None, "OPERATIONS").id == "a"


def test_select_agent_is_deterministic_and_falls_back_by_type(tmp_path):
    store = AgentCatalogStore(tmp_path / "catalog.json")
    store.reconcile([_agent("z-ops"), _agent("a-ops"), _agent("sales", agent_type="SALES"), _agent("unknown", agent_type="ROBOT")])

    assert store.select_agent("org-1", "SALES").id == "sales"
    assert store.select_agent("org-1", "MARKETING").id == "a-ops"  # no MARKETING/CHIEF_OF_STAFF: OPERATIONS, lowest id
    assert all(e.id != "unknown" for e in [store.select_agent("org-1", "ROBOT")])


@pytest.mark.asyncio
async def test_fetch_and_reconcile_raises_without_a_configured_secret(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", None)
    store = AgentCatalogStore(tmp_path / "catalog.json")

    with pytest.raises(AgentCatalogError):
        await fetch_and_reconcile(store)
