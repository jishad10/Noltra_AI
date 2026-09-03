from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.deps import get_llm_client, get_memory, get_orchestrator, get_registry, get_runner
from app.main import app
from src.agents import AgentRunner
from src.config import settings
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.orchestrator import Orchestrator
from src.tools.registry import build_default_registry
from src.types import ToolContext

from .conftest import auth_headers, make_token
from .fakes import ScriptedLLM, tool_call


def make_client(script: list[LLMTurn]) -> TestClient:
    registry = build_default_registry()
    memory = MemoryStore()
    llm = ScriptedLLM(script)
    runner = AgentRunner(registry, llm)
    orchestrator = Orchestrator(registry, memory, llm)

    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_runner] = lambda: runner
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[get_llm_client] = lambda: llm
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Tool scoping
# ---------------------------------------------------------------------------


def test_meta_tools_registered_and_scoped_correctly():
    client = make_client([])
    marketing_tools = {t["name"] for t in client.get("/api/v1/tools/agent/marketing_agent").json()}
    support_tools = {t["name"] for t in client.get("/api/v1/tools/agent/support_agent").json()}

    assert {"meta.get_connection", "meta.get_page_posts", "meta.get_page_insights", "meta.get_page_overview"} <= marketing_tools
    assert {"meta.get_post_comments", "meta.get_page_messages"} <= support_tools
    assert "meta.get_post_comments" not in marketing_tools
    assert "meta.get_page_posts" not in support_tools


# ---------------------------------------------------------------------------
# Request-level JWT handling (chat endpoint)
# ---------------------------------------------------------------------------


def test_chat_without_authorization_header_is_401():
    client = make_client([])
    response = client.post("/api/v1/chat", json={"message": "Create a task"})
    assert response.status_code == 401


def test_chat_with_invalid_authorization_header_is_401():
    client = make_client([])
    response = client.post(
        "/api/v1/chat",
        json={"message": "hi"},
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert response.status_code == 401


def test_meta_tool_without_token_fails_cleanly():
    """No Authorization header on the request -> the tool itself reports the auth gap."""
    registry = build_default_registry()
    ctx = ToolContext(organization_id="org-1", user_id="user-1", agent_name="marketing_agent", request_id="req-1")
    result = registry.invoke("meta.get_connection", {}, ctx)
    assert result.success is False
    assert "authenticated" in result.error.lower()


def test_meta_tool_forwards_request_jwt_to_backend(monkeypatch):
    captured = {}

    def fake_get(url, headers=None, params=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["params"] = params

        class _Resp:
            status_code = 200

            def json(self):
                return {"data": {"metadata": {"pages": [{"id": "p1", "name": "Page One", "instagramBusinessAccount": None}]}}}

        return _Resp()

    monkeypatch.setattr("src.tools.meta.httpx.get", fake_get)

    registry = build_default_registry()
    token = make_token()
    ctx = ToolContext(organization_id="org-1", user_id="user-1", agent_name="marketing_agent", request_id="req-1", access_token=token)
    result = registry.invoke("meta.get_connection", {}, ctx)

    assert result.success is True
    assert result.data["data"]["metadata"]["pages"][0]["id"] == "p1"
    assert captured["headers"]["Authorization"] == f"Bearer {token}"
    assert captured["url"] == f"{settings.backend_api_url}/api/v1/meta/connection"


def test_meta_tool_relays_backend_error(monkeypatch):
    def fake_get(url, headers=None, params=None, timeout=None):
        class _Resp:
            status_code = 403

            def json(self):
                return {"message": "Not permitted for this page."}

        return _Resp()

    monkeypatch.setattr("src.tools.meta.httpx.get", fake_get)

    registry = build_default_registry()
    ctx = ToolContext(organization_id="org-1", user_id="user-1", agent_name="marketing_agent", request_id="req-1", access_token=make_token())
    result = registry.invoke("meta.get_page_posts", {"page_id": "p1"}, ctx)

    assert result.success is False
    assert result.error == "Not permitted for this page."


def test_meta_tool_rejects_conflicting_date_params():
    registry = build_default_registry()
    ctx = ToolContext(organization_id="org-1", user_id="user-1", agent_name="marketing_agent", request_id="req-1", access_token=make_token())
    result = registry.invoke("meta.get_page_posts", {"page_id": "p1", "date": "2026-08-01", "from_date": "2026-08-01"}, ctx)
    assert result.success is False
    assert "date" in result.error.lower()


def test_meta_tool_requires_paired_from_to_date():
    registry = build_default_registry()
    ctx = ToolContext(organization_id="org-1", user_id="user-1", agent_name="marketing_agent", request_id="req-1", access_token=make_token())
    result = registry.invoke("meta.get_page_posts", {"page_id": "p1", "from_date": "2026-08-01"}, ctx)
    assert result.success is False
    assert "together" in result.error.lower()


def test_calendar_tools_are_registered_and_scoped_to_operations():
    client = make_client([])
    names = {t["name"] for t in client.get("/api/v1/tools/agent/operations_agent").json()}

    assert {
        "calendar.list_connections",
        "calendar.set_default",
        "calendar.create_event",
        "calendar.list_events",
        "calendar.get_event",
        "calendar.update_event",
        "calendar.find_availability",
    } <= names


def test_calendar_event_tool_forwards_token_and_translates_payload(monkeypatch):
    captured = {}

    def fake_post(url, headers=None, params=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, params=params, json=json)

        class _Resp:
            status_code = 201
            text = ""

            def json(self):
                return {"success": True, "data": {"id": "event-1"}}

        return _Resp()

    monkeypatch.setattr("src.tools.calendar.httpx.post", fake_post)
    registry = build_default_registry()
    token = make_token()
    ctx = ToolContext("org-1", "user-1", "operations_agent", "req-1", access_token=token)
    result = registry.invoke(
        "calendar.create_event",
        {
            "title": "Planning",
            "start_time": "2026-09-10T10:00:00.000Z",
            "end_time": "2026-09-10T10:30:00.000Z",
            "attendees": ["guest@example.com"],
            "timezone": "Asia/Dhaka",
            "reminder_minutes_before_start": 15,
        },
        ctx,
    )

    assert result.success is True
    assert captured["headers"]["Authorization"] == f"Bearer {token}"
    assert captured["url"] == f"{settings.backend_api_url}/api/v1/calendar/events"
    assert captured["json"]["startTime"] == "2026-09-10T10:00:00.000Z"
    assert captured["json"]["reminderMinutesBeforeStart"] == 15


def test_calendar_list_events_maps_filters_and_relays_errors(monkeypatch):
    captured = {}

    def fake_get(url, headers=None, params=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, params=params)

        class _Resp:
            status_code = 403
            text = ""

            def json(self):
                return {"message": "Calendar access denied."}

        return _Resp()

    monkeypatch.setattr("src.tools.calendar.httpx.get", fake_get)
    registry = build_default_registry()
    ctx = ToolContext("org-1", "user-1", "operations_agent", "req-1", access_token=make_token())
    result = registry.invoke(
        "calendar.list_events",
        {"page": 2, "limit": 10, "provider": "GOOGLE_CALENDAR", "from_time": "2026-09-01", "to_time": "2026-09-30"},
        ctx,
    )

    assert result.success is False
    assert result.error == "Calendar access denied."
    assert captured["params"] == {
        "page": 2,
        "limit": 10,
        "provider": "GOOGLE_CALENDAR",
        "from": "2026-09-01",
        "to": "2026-09-30",
    }


# ---------------------------------------------------------------------------
# End-to-end: token on the HTTP request reaches the tool via chat
# ---------------------------------------------------------------------------


def test_chat_token_reaches_meta_tool(monkeypatch):
    captured = {}

    def fake_get(url, headers=None, params=None, timeout=None):
        captured["headers"] = headers

        class _Resp:
            status_code = 200

            def json(self):
                return {"data": {"metadata": {"pages": []}}}

        return _Resp()

    monkeypatch.setattr("src.tools.meta.httpx.get", fake_get)

    client = make_client(
        [
            LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "marketing_agent", "task_description": "Check our Meta connection"})]),
            LLMTurn(content=None, tool_calls=[tool_call("meta.get_connection", {})]),
            LLMTurn(content="No pages connected yet.", tool_calls=[]),
            LLMTurn(content="No pages connected yet.", tool_calls=[]),
        ]
    )
    token = make_token()
    response = client.post(
        "/api/v1/chat",
        json={"message": "Check our Meta connection"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert captured["headers"]["Authorization"] == f"Bearer {token}"


def test_chat_identity_comes_from_token_not_body():
    client = make_client(
        [
            LLMTurn(content="Hi there.", tool_calls=[]),
        ]
    )
    response = client.post(
        "/api/v1/chat",
        json={"message": "hi"},
        headers=auth_headers(user_id="user-42", organization_id="org-42"),
    )
    assert response.status_code == 200
