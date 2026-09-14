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


@pytest.mark.asyncio
async def test_fetch_and_reconcile_raises_without_a_configured_secret(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", None)
    store = AgentCatalogStore(tmp_path / "catalog.json")

    with pytest.raises(AgentCatalogError):
        await fetch_and_reconcile(store)
