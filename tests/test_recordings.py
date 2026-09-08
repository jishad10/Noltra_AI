from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.deps import get_llm_client, get_memory, get_registry
from app.main import app
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.tools.registry import build_default_registry

from .conftest import auth_headers
from .fakes import ScriptedLLM, tool_call


def make_client(script: list[LLMTurn]) -> TestClient:
    registry = build_default_registry()
    memory = MemoryStore()
    llm = ScriptedLLM(script)

    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_llm_client] = lambda: llm
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


VALID_ANALYSIS_ARGS = {
    "agents": ["operations_agent"],
    "tasks": [
        {
            "name": "Schedule meeting with Mahbubur",
            "type": "zoom_meeting",
            "agent_name": "operations_agent",
            "tool_name": "calendar.create_event",
            "required_body": {
                "title": "Meeting with Mahbubur",
                "start_time": "2026-05-13T10:00:00Z",
                "end_time": "2026-05-13T10:30:00Z",
            },
        },
        {
            # Not a valid tool/agent combination (crm belongs to sales_agent, not operations_agent) - dropped.
            "name": "Invalid combo",
            "type": "regular_task",
            "agent_name": "operations_agent",
            "tool_name": "crm.create_deal",
            "required_body": {"name": "Acme", "value": 100, "stage": "won"},
        },
        {
            # Missing required fields for calendar.create_event - dropped.
            "name": "Incomplete task",
            "type": "meeting",
            "agent_name": "operations_agent",
            "tool_name": "calendar.create_event",
            "required_body": {"title": "No times given"},
        },
    ],
    "sentiment_analysis": {"score": {"positive": 70, "neutral": 20, "negative": 10}},
    "customer_intelligence": {"health_score": 82, "risk_level": "low"},
    "pattern_detection": {
        "value_proposition": 60,
        "pricing_objection": 10,
        "budget_approval": 40,
        "market_trends": 5,
        "follow_up_requests": 75,
    },
}


def test_analyze_recording_returns_structured_analysis():
    client = make_client([LLMTurn(content=None, tool_calls=[tool_call("submit_call_analysis", VALID_ANALYSIS_ARGS)])])
    response = client.post(
        "/api/v1/recordings/analyze",
        json={
            "transcript": "We agreed to meet on Zoom with Mahbubur next week to finalize the proposal.",
            "source": "zoom",
            "participants": ["Mahbubur"],
        },
        headers=auth_headers(),
    )
    assert response.status_code == 200
    body = response.json()

    assert body["agents"] == ["operations_agent"]
    assert len(body["tasks"]) == 1
    task = body["tasks"][0]
    assert task["tool_name"] == "calendar.create_event"
    assert task["required_body"]["title"] == "Meeting with Mahbubur"

    assert body["sentiment_analysis"]["score"] == {"positive": 70.0, "neutral": 20.0, "negative": 10.0}
    assert body["customer_intelligence"] == {"health_score": 82.0, "risk_level": "low"}
    assert body["pattern_detection"]["follow_up_requests"] == 75.0


def test_analyze_recording_without_authorization_header_is_401():
    client = make_client([])
    response = client.post(
        "/api/v1/recordings/analyze",
        json={"transcript": "hello", "source": "call"},
    )
    assert response.status_code == 401


def test_analyze_recording_rejects_blank_transcript():
    client = make_client([])
    response = client.post(
        "/api/v1/recordings/analyze",
        json={"transcript": "   ", "source": "call"},
        headers=auth_headers(),
    )
    assert response.status_code == 422
