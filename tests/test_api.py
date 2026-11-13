from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.deps import get_llm_client, get_memory, get_registry, get_runner
from app.main import app
from src.agents import AgentRunner
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.tools.registry import build_default_registry

from .conftest import auth_headers
from .fakes import ScriptedLLM, tool_call


def make_client(script: list[LLMTurn], registry=None) -> TestClient:
    registry = registry if registry is not None else build_default_registry()
    memory = MemoryStore()
    llm = ScriptedLLM(script)
    runner = AgentRunner(registry, llm)

    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_runner] = lambda: runner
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


def test_run_agent_directly(main_backend):
    main_backend.on("/api/v1/tasks", {"success": True, "data": {"items": [], "pagination": {"page": 1, "limit": 20, "total": 0, "pages": 0}}})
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
    assert main_backend.calls[0]["params"]["statusGroup"] == "PENDING"  # the real Noltra task list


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


def test_memory_facts_roundtrip():
    client = make_client([])
    create = client.post(
        "/api/v1/memory/org-1/facts",
        json={"entity_type": "contact", "entity_id": "contact-1", "fact": "prefers email over calls"},
    )
    assert create.status_code == 200
    listed = client.get("/api/v1/memory/org-1/facts")
    assert any(f["fact"] == "prefers email over calls" for f in listed.json())


