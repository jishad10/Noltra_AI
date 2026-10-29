from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.deps import get_orchestrator
from app.main import app
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.orchestrator import Orchestrator
from src.tools.registry import build_default_registry

from .conftest import auth_headers, sse_events
from .fakes import ScriptedLLM, StreamingScriptedLLM, tool_call

PIPELINE_SCRIPT = [
    LLMTurn(content=None, tool_calls=[tool_call("delegate_to_agent", {"agent_name": "operations_agent", "task_description": "List the open tasks"})]),
    LLMTurn(content=None, tool_calls=[tool_call("tasks.list_open_tasks", {})]),
    LLMTurn(content="There are no open tasks.", tool_calls=[]),
    LLMTurn(content="You have no open tasks right now.", tool_calls=[]),
]


def make_client(llm: ScriptedLLM) -> TestClient:
    orchestrator = Orchestrator(build_default_registry(), MemoryStore(), llm)
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


def stream(client: TestClient, body: dict) -> list[tuple[str, dict]]:
    response = client.post("/api/v1/chat", json=body, headers=auth_headers())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return sse_events(response.text)


def test_stream_reports_activity_then_ends_with_the_chat_response():
    events = stream(make_client(ScriptedLLM(list(PIPELINE_SCRIPT))), {"message": "What is still open?"})

    stages = [(data["stage"], data["agent"]) for name, data in events if name == "activity"]
    assert stages == [
        ("planning", "orchestrator"),
        ("delegating", "operations_agent"),
        ("tool_started", "operations_agent"),
        ("tool_finished", "operations_agent"),
        ("agent_finished", "operations_agent"),
        ("reviewing", "orchestrator"),
    ]
    delegating = next(data for name, data in events if name == "activity" and data["stage"] == "delegating")
    assert delegating["agent_display_name"] == "Busy"
    assert delegating["task"] == "List the open tasks"
    tool_finished = next(data for name, data in events if name == "activity" and data["stage"] == "tool_finished")
    assert tool_finished["tool"] == "tasks.list_open_tasks"
    assert tool_finished["success"] is True

    name, result = events[-1]
    assert name == "result"
    assert set(result) == {"request_id", "summary", "agent_results", "pending_confirmations", "clarifying_question"}
    assert result["summary"] == "You have no open tasks right now."
    assert result["agent_results"][0]["agent_name"] == "operations_agent"
    assert result["agent_results"][0]["tool_calls"][0]["tool_name"] == "tasks.list_open_tasks"


def test_stream_sends_summary_text_as_it_is_written():
    events = stream(make_client(StreamingScriptedLLM(list(PIPELINE_SCRIPT))), {"message": "What is still open?"})

    text = "".join(data["text"] for name, data in events if name == "text_delta")
    assert text.strip() == "You have no open tasks right now."
    assert events[-1][1]["summary"] == "You have no open tasks right now."


def test_stream_resets_text_that_turned_out_to_be_tool_call_preamble():
    llm = StreamingScriptedLLM(
        [
            LLMTurn(content="Let me check.", tool_calls=[tool_call("delegate_to_agent", {"agent_name": "operations_agent", "task_description": "List the open tasks"})]),
            *PIPELINE_SCRIPT[1:],
        ]
    )
    events = stream(make_client(llm), {"message": "What is still open?"})

    names = [name for name, _ in events]
    assert names.index("text_reset") < names.index("result")
    after_reset = names[names.index("text_reset") :]
    text = "".join(data["text"] for name, data in events[len(names) - len(after_reset) :] if name == "text_delta")
    assert text.strip() == "You have no open tasks right now."


def test_stream_clarifying_question_is_the_result():
    llm = ScriptedLLM([LLMTurn(content=None, tool_calls=[tool_call("ask_clarifying_question", {"question": "Which customer?"})])])
    events = stream(make_client(llm), {"message": "Follow up with them"})

    name, result = events[-1]
    assert name == "result"
    assert result["clarifying_question"] == "Which customer?"


def test_stream_model_failure_is_an_error_event():
    class FailingLLM(ScriptedLLM):
        async def complete(self, **kwargs):
            raise RuntimeError("OpenAI request failed: unavailable")

    events = stream(make_client(FailingLLM([])), {"message": "What is still open?"})

    assert events[-1] == ("error", {"status": 503, "detail": "OpenAI request failed: unavailable"})


def test_stream_rejects_a_bad_request_before_streaming():
    client = make_client(ScriptedLLM([]))
    response = client.post("/api/v1/chat", json={"message": "Hello", "agent": "Not a Noltra agent"}, headers=auth_headers())
    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")


def test_stream_without_authorization_header_is_401():
    client = make_client(ScriptedLLM([]))
    response = client.post("/api/v1/chat", json={"message": "hi"})
    assert response.status_code == 401
