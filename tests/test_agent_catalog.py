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
async def test_fetch_and_reconcile_raises_without_a_configured_secret(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", None)
    store = AgentCatalogStore(tmp_path / "catalog.json")

    with pytest.raises(AgentCatalogError):
        await fetch_and_reconcile(store)
