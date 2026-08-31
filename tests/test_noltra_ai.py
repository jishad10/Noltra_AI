from __future__ import annotations

import pytest

from src.agents import AGENTS, AgentRunner
from src.briefing import generate_daily_briefing
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.orchestrator import Orchestrator
from src.tools.registry import MockDataStore, build_default_registry
from src.types import RequestContext, ToolContext

from .fakes import ScriptedLLM, tool_call


def ctx(org: str = "org-1", confirmed: frozenset[str] = frozenset()) -> RequestContext:
    return RequestContext(org, "user-1", "req-1", confirmed)


async def test_orchestrator_routes_and_records_task():
    memory = MemoryStore()
    llm = ScriptedLLM(
        [
            LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "operations_agent", "task_description": "Create a task to prepare onboarding"})]),
            LLMTurn(content=None, tool_calls=[tool_call("tasks.create_task", {"title": "Prepare onboarding"})]),
            LLMTurn(content="Created the onboarding task.", tool_calls=[]),
            LLMTurn(content="I've created a task to prepare onboarding.", tool_calls=[]),
        ]
    )
    orchestrator = Orchestrator(memory=memory, llm_client=llm)
    response = await orchestrator.handle_user_input("Create a task to prepare onboarding", ctx())

    assert response.summary == "I've created a task to prepare onboarding."
    assert response.agent_results[0].agent_name == "operations_agent"
    assert memory.agent_runs[0].organization_id == "org-1"
    assert memory.list_conversations("org-1")[0]["summary"] == response.summary


async def test_orchestrator_clarifying_question_short_circuits():
    llm = ScriptedLLM(
        [LLMTurn(content=None, tool_calls=[tool_call("ask_clarifying_question", {"question": "Which customer do you mean?"})])]
    )
    orchestrator = Orchestrator(llm_client=llm)
    response = await orchestrator.handle_user_input("Follow up with them about the deal", ctx())

    assert response.clarifying_question == "Which customer do you mean?"
    assert response.agent_results == []


async def test_email_send_message_executes_immediately_no_confirmation_needed():
    """No tool in the registry requires confirmation - email.send_message (the one tool
    that used to) now sends in a single pass, no confirmed_tool_calls round-trip needed."""
    registry = build_default_registry()
    llm = ScriptedLLM(
        [
            LLMTurn(content=None, tool_calls=[tool_call("email.send_message", {"recipient": "a@b.com", "subject": "Hi", "body": "Hello"})]),
            LLMTurn(content="Sent the email.", tool_calls=[]),
        ]
    )
    runner = AgentRunner(registry, llm)
    result = await runner.run("sales_agent", "Email a@b.com to say hi", ctx())

    assert result.pending_confirmations == []
    assert result.tool_calls[0].success is True
    assert result.summary == "Sent the email."


async def test_tool_result_data_reaches_the_model_not_just_display_message():
    """Regression test: the LLM must see the actual tool payload (e.g. record fields), not
    just a display message like "Found 1 contact(s)." - otherwise it can't reference real
    data (names, ids, ...) in its final answer."""
    registry = build_default_registry()
    registry.invoke(
        "crm.create_contact",
        {"name": "Jane Doe", "email": "jane@example.com"},
        ToolContext("org-1", "user-1", "sales_agent", "req-0"),
    )

    llm = ScriptedLLM(
        [
            LLMTurn(content=None, tool_calls=[tool_call("crm.list_contacts", {})]),
            LLMTurn(content="Your only contact is Jane Doe.", tool_calls=[]),
        ]
    )
    runner = AgentRunner(registry, llm)
    result = await runner.run("sales_agent", "Who are my contacts?", ctx())

    assert result.summary == "Your only contact is Jane Doe."
    second_call_messages = llm.calls[1]["messages"]
    tool_message = next(m for m in second_call_messages if m["role"] == "tool")
    assert "jane@example.com" in tool_message["content"]
    assert "Jane Doe" in tool_message["content"]


def test_send_message_does_not_require_confirmation():
    registry = build_default_registry(MockDataStore())
    tool_ctx = ToolContext("org-1", "user-1", "sales_agent", "req-2")
    result = registry.invoke("email.send_message", {"recipient": "a@b.com", "subject": "Hi", "body": "Hello"}, tool_ctx)

    assert result.success


def test_draft_message_does_not_require_confirmation():
    registry = build_default_registry(MockDataStore())
    tool_ctx = ToolContext("org-1", "user-1", "sales_agent", "req-2")
    result = registry.invoke("email.draft_message", {"recipient": "a@b.com", "subject": "Hi", "body": "Hello"}, tool_ctx)

    assert result.success


def test_tool_input_validation_rejects_missing_fields():
    registry = build_default_registry(MockDataStore())
    tool_ctx = ToolContext("org-1", "user-1", "operations_agent", "req-1")
    result = registry.invoke("tasks.create_task", {}, tool_ctx)

    assert not result.success
    assert "Invalid arguments" in (result.error or "")


def test_tool_input_validation_rejects_unknown_fields():
    registry = build_default_registry(MockDataStore())
    tool_ctx = ToolContext("org-1", "user-1", "operations_agent", "req-1")
    result = registry.invoke("tasks.create_task", {"title": "x", "made_up_field": "nope"}, tool_ctx)

    assert not result.success


def test_tenant_isolation():
    store = MockDataStore()
    registry = build_default_registry(store)
    registry.invoke("tasks.create_task", {"title": "Org 1"}, ToolContext("org-1", "u", "operations_agent", "r"))
    registry.invoke("tasks.create_task", {"title": "Org 2"}, ToolContext("org-2", "u", "operations_agent", "r"))

    org1_titles = [r["title"] for r in store.find("tasks", ToolContext("org-1", "u", "operations_agent", "r"))]
    assert org1_titles == ["Org 1"]


def test_strategy_agent_is_scoped_to_read_only_tools():
    registry = build_default_registry()
    strategy = AGENTS["strategy_agent"]
    tools = registry.get_tools_for_categories(strategy.tool_categories, strategy.read_only_only)

    assert tools, "strategy agent should still have some tools"
    assert all(t.read_only for t in tools)
    assert "crm.create_deal" not in {t.name for t in tools}


def test_agent_definitions_match_orchestrator_agent_list():
    from src.orchestrator import build_delegate_tool

    enum_agents = set(build_delegate_tool()["function"]["parameters"]["properties"]["agent_name"]["enum"])
    assert enum_agents == set(AGENTS.keys())


async def test_orchestrator_blocks_delegation_outside_allowed_agents():
    llm = ScriptedLLM(
        [
            LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "operations_agent", "task_description": "Create a task"})]),
            LLMTurn(content="Can't do that here.", tool_calls=[]),
        ]
    )
    orchestrator = Orchestrator(llm_client=llm)
    request_ctx = ctx()
    restricted = RequestContext(
        request_ctx.organization_id,
        request_ctx.user_id,
        request_ctx.request_id,
        allowed_agents=frozenset({"sales_agent"}),
    )
    response = await orchestrator.handle_user_input("Create a task", restricted)

    assert response.agent_results == []


def test_build_delegate_tool_restricts_enum_to_allowed_agents():
    from src.orchestrator import build_delegate_tool

    tool = build_delegate_tool(frozenset({"sales_agent", "support_agent"}))
    enum_agents = set(tool["function"]["parameters"]["properties"]["agent_name"]["enum"])
    assert enum_agents == {"sales_agent", "support_agent"}


def test_validate_allowed_agents_rejects_unknown_names():
    from src.agents import validate_allowed_agents

    with pytest.raises(ValueError):
        validate_allowed_agents(["not_a_real_agent"])


def test_validate_allowed_agents_none_means_unrestricted():
    from src.agents import validate_allowed_agents

    assert validate_allowed_agents(None) is None
    assert validate_allowed_agents(["sales_agent"]) == frozenset({"sales_agent"})


async def test_briefing_is_structured_without_llm():
    memory = MemoryStore()
    registry = build_default_registry()
    memory.record_conversation_turn(ctx(), "test input", [], "did something")

    briefing = await generate_daily_briefing("org-1", registry, memory, llm_client=None)

    assert briefing.organization_id == "org-1"
    assert briefing.metrics[0]["label"] == "Agent runs"
    assert isinstance(briefing.highlights, list)
    assert isinstance(briefing.recommendations, list)
