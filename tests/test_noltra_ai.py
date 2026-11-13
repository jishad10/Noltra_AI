from __future__ import annotations

import pytest

from src.agents import AGENTS, AgentRunner
from src.llm import LLMTurn
from src.tools.registry import build_default_registry
from src.types import RequestContext, ToolContext

from .fakes import ScriptedLLM, tool_call


def ctx(org: str = "org-1", confirmed: frozenset[str] = frozenset()) -> RequestContext:
    return RequestContext(org, "user-1", "req-1", confirmed)


def test_no_tool_can_write_business_data_directly():
    """Every CRM, task and email change is a proposal: it never reports success, so an
    agent can never claim a contact, deal, task or email was created or sent."""
    registry = build_default_registry()
    tool_ctx = ToolContext("org-1", "user-1", "sales_agent", "req-2", "token")
    for tool in registry.all_tools():
        if tool.read_only or tool.category not in ("crm", "tasks", "email"):
            continue
        args = {name: "x" for name, field in tool.input_model.model_fields.items() if field.is_required()}
        if tool.name == "crm.create_deal":
            args["value"] = 1
        result = registry.invoke(tool.name, args, tool_ctx)
        assert not result.success, tool.name
        assert "proposal" in (result.error or ""), tool.name


async def test_contact_lookup_reads_real_noltra_contacts_with_the_users_own_token(main_backend):
    """The model sees the real record fields Main Backend returned, and the request
    is made with the signed-in user's token so Main Backend scopes it."""
    main_backend.on("/api/v1/contacts", {"success": True, "data": {
        "items": [{"id": "c1", "name": "Jane Doe", "email": "jane@example.com"}],
        "pagination": {"page": 1, "limit": 20, "total": 1, "pages": 1},
    }})
    llm = ScriptedLLM(
        [
            LLMTurn(content=None, tool_calls=[tool_call("crm.list_contacts", {"search": "Jane"})]),
            LLMTurn(content="Your contact is Jane Doe.", tool_calls=[]),
        ]
    )
    runner = AgentRunner(build_default_registry(), llm)
    request_ctx = RequestContext("org-1", "user-1", "req-1", access_token="user-token")
    result = await runner.run("sales_agent", "Find Jane", request_ctx)

    assert result.summary == "Your contact is Jane Doe."
    [call] = main_backend.calls
    assert call["headers"]["Authorization"] == "Bearer user-token"
    assert call["params"]["search"] == "Jane"
    tool_message = next(m for m in llm.calls[1]["messages"] if m["role"] == "tool")
    assert "jane@example.com" in tool_message["content"]


def test_reads_without_a_signed_in_session_fail_instead_of_guessing():
    registry = build_default_registry()
    result = registry.invoke("crm.list_contacts", {}, ToolContext("org-1", "user-1", "sales_agent", "req-1"))

    assert not result.success
    assert "signed-in" in (result.error or "")


def test_availability_is_read_for_the_signed_in_user(main_backend, monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "ai_actions_shared_secret", "svc-secret")
    main_backend.on("/api/v1/ai-internal/organizations/org-1/calendar/availability", {
        "dataAvailability": {"availability": "AVAILABLE"},
        "availability": {"availability": "AVAILABLE", "suggestions": [{"startsAt": "2099-01-02T04:00:00.000Z", "endsAt": "2099-01-02T04:30:00.000Z"}]},
    })
    registry = build_default_registry()
    result = registry.invoke("calendar.find_availability", {"date": "2099-01-02", "timezone": "Asia/Dhaka"},
                             ToolContext("org-1", "user-1", "operations_agent", "req-1", "token"))

    assert result.success
    assert result.data["freeSlots"] == ["10:00-10:30"]
    [call] = main_backend.calls
    assert call["headers"]["x-ai-actions-secret"] == "svc-secret"
    assert call["params"]["requesterUserId"] == "user-1"


def test_tool_input_validation_rejects_missing_fields():
    registry = build_default_registry()
    tool_ctx = ToolContext("org-1", "user-1", "operations_agent", "req-1")
    result = registry.invoke("tasks.create_task", {}, tool_ctx)

    assert not result.success
    assert "Invalid arguments" in (result.error or "")


def test_tool_input_validation_rejects_unknown_fields():
    registry = build_default_registry()
    tool_ctx = ToolContext("org-1", "user-1", "operations_agent", "req-1")
    result = registry.invoke("tasks.create_task", {"title": "x", "made_up_field": "nope"}, tool_ctx)

    assert not result.success


def test_strategy_agent_is_scoped_to_read_only_tools():
    registry = build_default_registry()
    strategy = AGENTS["strategy_agent"]
    tools = registry.get_tools_for_categories(strategy.tool_categories, strategy.read_only_only)

    assert tools, "strategy agent should still have some tools"
    assert all(t.read_only for t in tools)
    assert "crm.create_deal" not in {t.name for t in tools}


def test_validate_allowed_agents_rejects_unknown_names():
    from src.agents import validate_allowed_agents

    with pytest.raises(ValueError):
        validate_allowed_agents(["not_a_real_agent"])


def test_validate_allowed_agents_none_means_unrestricted():
    from src.agents import validate_allowed_agents

    assert validate_allowed_agents(None) is None
    assert validate_allowed_agents(["sales_agent"]) == frozenset({"sales_agent"})
