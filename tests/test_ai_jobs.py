from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.deps import get_llm_client, get_memory, get_orchestrator, get_registry
from app.main import app
from src.config import settings
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.tools.registry import build_default_registry

from .fakes import ScriptedLLM, tool_call


class FakeGateway:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.proposals: list[dict] = []

    async def source_context(self, organization_id: str, source_type: str, source_id: str):
        assert (organization_id, source_type, source_id) == ("org-1", "ZOOM_MEETING", "meeting-1")
        return {
            "startedAt": "2026-09-08T10:00:00Z",
            "participants": [{"name": "John Smith", "email": "john@example.com"}],
            "transcript": {"text": "Let's schedule a follow-up meeting tomorrow."},
        }

    async def organization_context(self, organization_id: str):
        return {"organizationId": organization_id, "timezone": "Asia/Dhaka", "credentials": "must-not-reach-model"}

    async def report_job_event(self, organization_id: str, job_id: str, event: dict):
        self.events.append((job_id, event))
        return {"accepted": True}

    async def submit_proposal(self, organization_id: str, proposal: dict):
        self.proposals.append(proposal)
        return {"duplicate": False, "id": "proposal-db-id"}

    async def report_agent_run(self, organization_id: str, event: dict):
        self.events.append((event["runId"], event))
        return {"accepted": True}

    async def message_context(self, organization_id: str, message_id: str, history_limit: int):
        return {"conversationId": "conversation-1", "message": {"id": message_id, "content": "What needs attention today?"}}

    async def store_message_response(self, organization_id: str, response: dict):
        self.response = response
        return {"id": "response-db-id"}

    async def submit_briefing(self, organization_id: str, briefing: dict):
        self.briefing = briefing
        return {"id": "briefing-db-id"}

    async def submit_metrics(self, organization_id: str, metrics: list[dict]):
        self.metrics = metrics
        return {"count": len(metrics)}


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


def test_analyze_source_job_reads_context_and_submits_a_meeting_proposal(monkeypatch):
    registry = build_default_registry()
    memory = MemoryStore()
    llm = ScriptedLLM(
        [
            LLMTurn(
                content=None,
                tool_calls=[
                    tool_call(
                        "submit_call_analysis",
                        {
                            "agents": ["operations_agent"],
                            "tasks": [
                                {
                                    "name": "Schedule follow-up",
                                    "type": "zoom_meeting",
                                    "agent_name": "operations_agent",
                                    "tool_name": "calendar.create_event",
                                    "required_body": {
                                        "title": "Follow-up",
                                        "start_time": "2026-09-09T10:00:00Z",
                                        "end_time": "2026-09-09T10:30:00Z",
                                    },
                                }
                            ],
                            "sentiment_analysis": {"score": {"positive": 70, "neutral": 20, "negative": 10}},
                            "customer_intelligence": {"health_score": 80, "risk_level": "low"},
                            "pattern_detection": {"value_proposition": 0, "pricing_objection": 0, "budget_approval": 0, "market_trends": 0, "follow_up_requests": 80},
                        },
                    )
                ],
            )
        ]
    )
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_llm_client] = lambda: llm
    gateway = FakeGateway()
    monkeypatch.setattr("app.routers.ai_jobs._gateway", lambda: gateway)
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    client = TestClient(app)
    response = client.post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "schemaVersion": "1.0",
            "jobId": "job-1",
            "organizationId": "org-1",
            "agent": {"id": "operations-agent", "name": "Operations Agent"},
            "source": {"type": "ZOOM_MEETING", "id": "meeting-1"},
        },
    )

    assert response.status_code == 200
    assert response.json()["submitted_proposals"][0]["action_type"] == "SCHEDULE_MEETING"
    assert gateway.proposals[0]["payload"]["timezone"] == "Asia/Dhaka"
    assert len(gateway.events) == 2
    assert gateway.proposals[0]["proposalId"] == "job-1-proposal-1"


def test_analyze_source_job_requires_service_credential():
    client = TestClient(app)
    response = client.post("/api/v1/ai/jobs/analyze-source", json={})
    assert response.status_code in {401, 503}


def test_chief_of_staff_reply_reads_backend_context_and_persists_response(monkeypatch):
    registry = build_default_registry()
    memory = MemoryStore()
    llm = ScriptedLLM([LLMTurn(content="Two items need your attention today.", tool_calls=[])])
    from src.orchestrator import Orchestrator

    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_orchestrator] = lambda: Orchestrator(registry, memory, llm)
    gateway = FakeGateway()
    monkeypatch.setattr("app.routers.ai_jobs._gateway", lambda: gateway)
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/chief-of-staff/reply", headers={"x-ai-actions-secret": "gateway-secret"},
        json={"organizationId": "org-1", "messageId": "message-1"},
    )

    assert response.status_code == 200
    assert gateway.response["sourceMessageId"] == "message-1"
    assert gateway.response["content"] == "Two items need your attention today."
    assert [event[1]["status"] for event in gateway.events] == ["RUNNING", "COMPLETED"]
