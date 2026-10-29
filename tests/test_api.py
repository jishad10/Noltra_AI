from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.deps import get_llm_client, get_memory, get_orchestrator, get_registry, get_runner
from app.main import app
from src.agents import AgentRunner
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.orchestrator import Orchestrator
from src.tools.registry import build_default_registry

from .conftest import auth_headers, chat_result
from .fakes import ScriptedLLM, tool_call


def make_client(script: list[LLMTurn], registry=None) -> TestClient:
    registry = registry if registry is not None else build_default_registry()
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


def test_health():
    client = make_client([])
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_list_agents():
    client = make_client([])
    response = client.get("/api/v1/agents")
    assert response.status_code == 200
    body = response.json()
    names = {a["name"] for a in body}
    assert names == {"sales_agent", "operations_agent", "support_agent", "marketing_agent", "strategy_agent", "design_agent"}
    display_names = {a["name"]: a["display_name"] for a in body}
    assert display_names == {
        "sales_agent": "Stitch",
        "operations_agent": "Busy",
        "support_agent": "Classy",
        "marketing_agent": "Sosi",
        "strategy_agent": "Dexter",
        "design_agent": "Happy",
    }
    genders = {a["name"]: a["gender"] for a in body if a["gender"] is not None}
    assert genders == {"operations_agent": "male", "support_agent": "female", "strategy_agent": "male", "design_agent": "female"}


def test_list_tools():
    client = make_client([])
    response = client.get("/api/v1/tools")
    assert response.status_code == 200
    tool_names = {t["name"] for t in response.json()}
    assert "tasks.create_task" in tool_names
    assert "email.send_message" in tool_names


def test_list_tools_for_unknown_agent_is_404():
    client = make_client([])
    response = client.get("/api/v1/tools/agent/not_a_real_agent")
    assert response.status_code == 404


def test_chat_delegates_and_returns_summary():
    client = make_client(
        [
            LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "operations_agent", "task_description": "Create a task to prepare onboarding"})]),
            LLMTurn(content=None, tool_calls=[tool_call("tasks.create_task", {"title": "Prepare onboarding"})]),
            LLMTurn(content="Created the onboarding task.", tool_calls=[]),
            LLMTurn(content="Done - onboarding task created.", tool_calls=[]),
        ]
    )
    response = client.post(
        "/api/v1/chat",
        json={"message": "Create a task to prepare onboarding"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    body = chat_result(response.text)
    assert body["summary"] == "Done - onboarding task created."
    assert body["agent_results"][0]["agent_name"] == "operations_agent"
    assert body["pending_confirmations"] == []


def test_chat_without_authorization_header_is_401():
    client = make_client([])
    response = client.post("/api/v1/chat", json={"message": "hi"})
    assert response.status_code == 401


def test_chat_refuses_a_mutating_tool_even_when_the_model_calls_one():
    """/api/v1/chat is read-only: a Task/Meeting/email may only come from an approved
    proposal. Withholding the spec is not enough - a model that calls the tool anyway
    must still be refused, or chat becomes a way around OWNER/ADMIN approval."""
    registry = build_default_registry()
    client = make_client(
        [
            LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "sales_agent", "task_description": "Email a@b.com to say hi"})]),
            LLMTurn(content=None, tool_calls=[tool_call("email.send_message", {"recipient": "a@b.com", "subject": "Hi", "body": "Hello"})]),
            LLMTurn(content="I cannot send that from here.", tool_calls=[]),
            LLMTurn(content="Sending email needs approval.", tool_calls=[]),
        ],
        registry=registry,
    )
    response = client.post(
        "/api/v1/chat",
        json={"message": "Email a@b.com to say hi"},
        headers=auth_headers(),
    )

    assert response.status_code == 200
    assert chat_result(response.text)["pending_confirmations"] == []
    assert registry.logs == []


def test_run_agent_directly():
    registry = build_default_registry()
    client = make_client(
        [
            LLMTurn(content=None, tool_calls=[tool_call("tasks.list_open_tasks", {})]),
            LLMTurn(content="There are no open tasks.", tool_calls=[]),
        ],
        registry=registry,
    )
    response = client.post(
        "/api/v1/agents/operations_agent/run",
        json={"task": "What is still open?"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()["summary"] == "There are no open tasks."
    assert [log.tool_name for log in registry.logs] == ["tasks.list_open_tasks"]


def test_run_unknown_agent_is_404():
    client = make_client([])
    response = client.post(
        "/api/v1/agents/not_a_real_agent/run",
        json={"task": "do something"},
        headers=auth_headers(),
    )
    assert response.status_code == 404


def test_run_agent_without_authorization_header_is_401():
    client = make_client([])
    response = client.post("/api/v1/agents/operations_agent/run", json={"task": "do something"})
    assert response.status_code == 401


def test_run_agent_outside_allowed_agents_is_403():
    client = make_client([])
    response = client.post(
        "/api/v1/agents/operations_agent/run",
        json={"task": "do something", "allowed_agents": ["sales_agent"]},
        headers=auth_headers(),
    )
    assert response.status_code == 403


def test_unknown_allowed_agent_is_400():
    client = make_client([])
    response = client.post(
        "/api/v1/agents/operations_agent/run",
        json={"task": "do something", "allowed_agents": ["not_a_real_agent"]},
        headers=auth_headers(),
    )
    assert response.status_code == 400


def test_chat_delegation_blocked_outside_allowed_agents():
    client = make_client(
        [
            LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "operations_agent", "task_description": "Create a task"})]),
            LLMTurn(content="Sorry, I can't do that with the current permissions.", tool_calls=[]),
        ]
    )
    response = client.post(
        "/api/v1/chat",
        json={"message": "Create a task", "allowed_agents": ["sales_agent"]},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert chat_result(response.text)["agent_results"] == []


def test_chat_accepts_a_persona_name_to_select_one_specialist():
    client = make_client(
        [
            LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "sales_agent", "task_description": "Summarize the pipeline"})]),
            LLMTurn(content="The sales pipeline has been summarized.", tool_calls=[]),
            LLMTurn(content="Here is the sales summary.", tool_calls=[]),
        ]
    )
    response = client.post(
        "/api/v1/chat",
        json={"message": "How is the sales pipeline?", "agent": "Stitch"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert chat_result(response.text)["agent_results"][0]["agent_name"] == "sales_agent"


def test_chat_rejects_an_unknown_persona_name():
    client = make_client([])
    response = client.post(
        "/api/v1/chat",
        json={"message": "Hello", "agent": "Not a Noltra agent"},
        headers=auth_headers(),
    )
    assert response.status_code == 400


def test_memory_facts_roundtrip():
    client = make_client([])
    create = client.post(
        "/api/v1/memory/org-1/facts",
        json={"entity_type": "contact", "entity_id": "contact-1", "fact": "prefers email over calls"},
    )
    assert create.status_code == 200
    listed = client.get("/api/v1/memory/org-1/facts")
    assert any(f["fact"] == "prefers email over calls" for f in listed.json())


def test_briefing_endpoint_falls_back_without_llm_call():
    client = make_client([])
    app.dependency_overrides[get_llm_client] = lambda: None  # exercise the deterministic fallback path
    response = client.get("/api/v1/briefing/org-1")
    assert response.status_code == 200
    body = response.json()
    assert body["organization_id"] == "org-1"
    assert {"label", "value"} <= body["metrics"][0].keys()
