from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.deps import get_agent_catalog, get_llm_client, get_memory, get_orchestrator, get_registry
from app.main import app
from src.agent_catalog import AgentCatalogEntry, AgentCatalogStore
from src.config import settings
from src.llm import LLMTurn
from src.memory import MemoryStore
from src.tools.registry import build_default_registry

from .fakes import ScriptedLLM, tool_call


def _seeded_catalog(tmp_path, organization_id: str = "org-1", agent_type: str = "OPERATIONS") -> AgentCatalogStore:
    """A catalog store pre-populated with one ACTIVE agent, as if a bootstrap or
    AGENT_UPSERTED event had already synchronized it (contract §0)."""
    store = AgentCatalogStore(tmp_path / "agent_catalog.json")
    store.apply_event(
        "seed-event-1",
        AgentCatalogEntry(
            id="66cc9bdfa847ea856c7b41a1",
            organization_id=organization_id,
            name="Layla",
            type=agent_type,
            status="ACTIVE",
            version=1,
        ),
    )
    return store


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


def test_analyze_source_job_uses_inline_context_and_returns_a_meeting_action(monkeypatch, tmp_path):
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
                            "summary": "The customer asked for a follow-up meeting.",
                            "sentiment_analysis": {"score": {"positive": 70, "neutral": 20, "negative": 10}},
                            "customer_intelligence": {"health_score": 80, "risk_level": "low"},
                            "pattern_detection": {"follow_up_requests": 80},
                            "classified_segments": [
                                {
                                    "category": "COMMITMENT",
                                    "text": "Let's schedule a follow-up meeting.",
                                    "speaker": "John Smith",
                                    "confidence": 0.9,
                                }
                            ],
                        },
                    )
                ],
            )
        ]
    )
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_agent_catalog] = lambda: _seeded_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    client = TestClient(app)
    response = client.post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "schemaVersion": "1.0",
            "jobId": "source-zoom_meeting-meeting-1",
            "organizationId": "org-1",
            "source": {"type": "ZOOM_MEETING", "id": "meeting-1"},
            "context": {
                "organizationId": "org-1",
                "source": {"type": "ZOOM_MEETING", "id": "meeting-1"},
                "occurredAt": "2026-09-08T10:00:00Z",
                "organization": {"organizationId": "org-1", "timezone": "Asia/Dhaka"},
                "effectiveTimezone": "Asia/Dhaka",
                "meeting": {"platform": "ZOOM", "participants": ["John Smith"], "transcriptAvailable": True},
                "transcript": {"text": "Let's schedule a follow-up meeting.", "wordCount": 6},
            },
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["requestId"] == "source-zoom_meeting-meeting-1"
    assert body["source"] == {"type": "ZOOM_MEETING", "id": "meeting-1"}
    assert "submitted_proposals" not in body
    (action,) = body["actions"]
    assert action["actionType"] == "SCHEDULE_MEETING"
    assert action["actionId"] == "source-zoom_meeting-meeting-1-meeting-001"
    assert action["proposedByAgent"] == {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS"}
    assert "riskLevel" not in action
    assert action["payload"]["timezone"] == "Asia/Dhaka"
    assert action["payload"]["startsAt"] == "2026-09-09T10:00:00Z"
    assert action.get("clarificationQuestions") is None
    assert body["analysis"]["summary"] == "The customer asked for a follow-up meeting."
    assert body["analysis"]["customerIntelligence"]["riskLevel"] == "LOW"
    assert body["analysis"]["patternDetection"] == {"followUpRequests": 80.0}
    assert body["analysis"]["classifiedSegments"] == [
        {
            "id": "segment-001",
            "category": "COMMITMENT",
            "text": "Let's schedule a follow-up meeting.",
            "speaker": "John Smith",
            "confidence": 0.9,
        }
    ]


def test_analyze_source_job_recovers_explicit_google_meeting_when_llm_omits_task(monkeypatch, tmp_path):
    """An ASR transcript can be explicit while the LLM only puts it in summary."""
    llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("submit_call_analysis", {
            "agents": ["operations_agent"],
            "tasks": [],
            "summary": "A project meeting is scheduled for September 15 at 3 PM in Dhaka.",
            "overall_confidence": 0.78,
            "sentiment_analysis": {"score": {"positive": 65, "neutral": 30, "negative": 5}},
            "customer_intelligence": {"health_score": 60, "risk_level": "low"},
            "pattern_detection": {"follow_up_requests": 85},
            "classified_segments": [],
        })])
    ])
    app.dependency_overrides[get_registry] = lambda: build_default_registry()
    app.dependency_overrides[get_memory] = MemoryStore
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_agent_catalog] = lambda: _seeded_catalog(tmp_path, "6a7d637faaab59e0624cde06")
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "jobId": "source-google_meet-6aa78f01648c58677afeb55d",
            "organizationId": "6a7d637faaab59e0624cde06",
            "source": {"type": "GOOGLE_MEET", "id": "6aa78f01648c58677afeb55d"},
            "context": {
                "occurredAt": "2026-09-14T06:06:54.585Z",
                "effectiveTimezone": "Asia/Dhaka",
                "meeting": {"participants": ["Business", "Meeting participant"]},
                "transcript": {"text": "Business: Join a meeting to discuss our project on September 15 at 3pm in Asia Dhaka."},
            },
        },
    )

    assert response.status_code == 200
    (action,) = response.json()["actions"]
    assert action["actionType"] == "SCHEDULE_MEETING"
    assert action["proposedByAgent"] == {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS"}
    assert action["payload"] == {
        "platform": "GOOGLE_MEET",
        "title": "Project review meeting",
        "agenda": "Review project progress, completion status, and timeline.",
        "startsAt": "2026-09-15T09:00:00.000Z",
        "timezone": "Asia/Dhaka",
        "durationMinutes": 30,
        "invitees": [],
        "sendBot": True,
    }


def test_analyze_source_job_asks_for_clarification_when_meeting_time_is_ambiguous(monkeypatch, tmp_path):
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
                                        "start_time": "tomorrow afternoon",
                                        "end_time": "tomorrow afternoon",
                                    },
                                }
                            ],
                            "summary": "The customer wants to meet again.",
                            "sentiment_analysis": {"score": {"positive": 70, "neutral": 20, "negative": 10}},
                            "customer_intelligence": {"health_score": 80, "risk_level": "low"},
                            "pattern_detection": {"follow_up_requests": 80},
                        },
                    )
                ],
            )
        ]
    )
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_agent_catalog] = lambda: _seeded_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "jobId": "job-1",
            "organizationId": "org-1",
            "source": {"type": "ZOOM_MEETING", "id": "meeting-1"},
            "context": {"transcript": {"text": "Let's meet tomorrow afternoon."}},
        },
    )

    assert response.status_code == 200
    (action,) = response.json()["actions"]
    assert action["payload"].get("startsAt") is None
    assert action["payload"].get("timezone") is None
    fields = {q["field"] for q in action["clarificationQuestions"]}
    assert fields == {"startsAt", "timezone"}
    assert {q["inputType"] for q in action["clarificationQuestions"]} == {"datetime", "text"}


def test_analyze_source_job_never_sends_a_display_name_as_an_invitee(monkeypatch, tmp_path):
    """`invitees` carries email addresses only; a named attendee becomes a question."""
    llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("submit_call_analysis", {
            "agents": ["operations_agent"],
            "tasks": [{
                "name": "Schedule project discussion",
                "type": "meeting",
                "agent_name": "operations_agent",
                "tool_name": "calendar.create_event",
                "required_body": {
                    "title": "Project discussion with Hassan",
                    "start_time": "2026-09-16T09:00:00Z",
                    "end_time": "2026-09-16T10:00:00Z",
                    "timezone": "Asia/Dhaka",
                    "attendees": ["Hassan", "saurav sarkar", "hassan@example.com"],
                },
            }],
            "summary": "A project discussion was requested.",
            "sentiment_analysis": {"score": {"positive": 70, "neutral": 20, "negative": 10}},
            "customer_intelligence": {"health_score": 80, "risk_level": "low"},
            "pattern_detection": {"follow_up_requests": 80},
        })])
    ])
    app.dependency_overrides[get_registry] = lambda: build_default_registry()
    app.dependency_overrides[get_memory] = MemoryStore
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_agent_catalog] = lambda: _seeded_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "jobId": "job-1",
            "organizationId": "org-1",
            "source": {"type": "GOOGLE_MEET", "id": "meeting-1"},
            "context": {"transcript": {"text": "Set up the project discussion with Hassan."}},
        },
    )

    assert response.status_code == 200
    (action,) = response.json()["actions"]
    assert action["payload"]["invitees"] == ["hassan@example.com"]
    (question,) = [q for q in action["clarificationQuestions"] if q["field"] == "invitees"]
    assert "Hassan" in question["question"] and "saurav sarkar" in question["question"]


def test_analyze_source_job_proposes_a_task_for_a_non_calendar_outcome(monkeypatch, tmp_path):
    """"Send the quotation" is a requested outcome, so it must reach the backend as a
    CREATE_TASK rather than being silently dropped for not being a task/calendar tool."""
    llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("submit_call_analysis", {
            "agents": ["sales_agent"],
            "tasks": [{
                "name": "Send the quotation to Hassan",
                "type": "follow_up_email",
                "agent_name": "sales_agent",
                "tool_name": "email.send_message",
                "required_body": {
                    "recipient": "hassan@example.com",
                    "subject": "Your quotation",
                    "body": "Attaching the quotation we discussed.",
                },
            }],
            "summary": "The customer asked for the quotation.",
            "sentiment_analysis": {"score": {"positive": 70, "neutral": 20, "negative": 10}},
            "customer_intelligence": {"health_score": 80, "risk_level": "low"},
            "pattern_detection": {"follow_up_requests": 80},
        })])
    ])
    app.dependency_overrides[get_registry] = lambda: build_default_registry()
    app.dependency_overrides[get_memory] = MemoryStore
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_agent_catalog] = lambda: _seeded_catalog(tmp_path)
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "jobId": "job-1",
            "organizationId": "org-1",
            "source": {"type": "GOOGLE_MEET", "id": "meeting-1"},
            "context": {"transcript": {"text": "Please send the quotation over."}},
        },
    )

    assert response.status_code == 200
    (action,) = response.json()["actions"]
    assert action["actionType"] == "CREATE_TASK"
    assert action["payload"]["title"] == "Send the quotation to Hassan"
    assert action["payload"]["description"] == "Attaching the quotation we discussed."
    assert action.get("clarificationQuestions") is None


def test_analyze_source_job_returns_503_when_no_active_agent_can_be_synchronized(monkeypatch, tmp_path):
    """Never hide a missing catalog behind a misleading empty actions response."""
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
                                    "name": "Follow up",
                                    "type": "regular_task",
                                    "agent_name": "operations_agent",
                                    "tool_name": "tasks.create_task",
                                    "required_body": {"title": "Send the revised proposal"},
                                }
                            ],
                            "summary": "The customer asked for a revised proposal.",
                            "sentiment_analysis": {"score": {"positive": 50, "neutral": 40, "negative": 10}},
                            "customer_intelligence": {"health_score": 70, "risk_level": "medium"},
                            "pattern_detection": {},
                        },
                    )
                ],
            )
        ]
    )
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[get_memory] = lambda: memory
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_agent_catalog] = lambda: AgentCatalogStore(tmp_path / "empty_catalog.json")
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "jobId": "job-2",
            "organizationId": "org-1",
            "source": {"type": "ZOOM_MEETING", "id": "meeting-2"},
            "context": {"transcript": {"text": "Please send the revised proposal."}},
        },
    )

    assert response.status_code == 503
    assert "Could not synchronize the agent catalog" in response.json()["detail"]


def test_analyze_source_job_requires_service_credential():
    client = TestClient(app)
    response = client.post("/api/v1/ai/jobs/analyze-source", json={})
    assert response.status_code in {401, 503}


def test_analyze_source_job_returns_retryable_503_before_bootstrap_completes(monkeypatch, tmp_path):
    """Existing agents may never have produced an incremental event - a cold start
    with auto-bootstrap enabled must refuse rather than silently return `actions: []`
    before the catalog has been loaded even once."""
    catalog = AgentCatalogStore(tmp_path / "not_ready.json")
    catalog.ready = False
    app.dependency_overrides[get_agent_catalog] = lambda: catalog
    # Not exercised (the 503 short-circuits before they'd be used), but FastAPI
    # resolves every Depends() before the route body runs, so these still need a
    # working override rather than falling through to the real app state.
    app.dependency_overrides[get_registry] = lambda: build_default_registry()
    app.dependency_overrides[get_memory] = lambda: MemoryStore()
    app.dependency_overrides[get_llm_client] = lambda: ScriptedLLM([])
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    monkeypatch.setattr(settings, "agent_catalog_auto_bootstrap", True)

    response = TestClient(app).post(
        "/api/v1/ai/jobs/analyze-source",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "jobId": "job-3",
            "organizationId": "org-1",
            "source": {"type": "ZOOM_MEETING", "id": "meeting-3"},
            "context": {"transcript": {"text": "Please send the revised proposal."}},
        },
    )

    assert response.status_code == 503


def test_refine_action_resolves_a_clarified_meeting_time_with_correct_utc_math(monkeypatch):
    """Asia/Dhaka is UTC+6, so 3:00 PM local on 2026-09-15 is 09:00 UTC that same
    day - the model must never be trusted to compute that arithmetic itself."""
    llm = ScriptedLLM(
        [
            LLMTurn(
                content=None,
                tool_calls=[
                    tool_call(
                        "resolve_action_clarification",
                        {
                            "payload_updates": {},
                            "date_time_resolution": {
                                "field": "startsAt",
                                "local_date": "2026-09-15",
                                "local_time": "15:00:00",
                                "timezone": "Asia/Dhaka",
                            },
                            "resolved": True,
                            "clarification_questions": [],
                        },
                    )
                ],
            )
        ]
    )
    app.dependency_overrides[get_llm_client] = lambda: llm
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/actions/refine",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "requestId": "source-zoom_meeting-meeting-1",
            "proposal": {
                "id": "66dd9bdfa847ea856c7b41d2",
                "proposalId": "source-zoom_meeting-meeting-1:source-zoom_meeting-meeting-1-meeting-002",
                "requestId": "source-zoom_meeting-meeting-1",
                "actionType": "SCHEDULE_MEETING",
                "proposedByAgent": {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS"},
                "source": {"type": "ZOOM_MEETING", "id": "meeting-1"},
                "payload": {"platform": "ZOOM", "title": "Project follow-up meeting", "timezone": "Asia/Dhaka"},
                "clarificationQuestions": [
                    {"id": "meeting-start-time", "field": "startsAt", "question": "What time should the meeting start?", "inputType": "TIME", "required": True}
                ],
                "clarificationAnswers": {},
            },
            "clarification": {"questionId": "meeting-start-time", "answer": "September 15, 2026 at 3:00 PM Asia/Dhaka"},
        },
    )

    assert response.status_code == 200
    action = response.json()["action"]
    # actionId came from proposalId (no actionId field was sent) - never a guessed -001.
    assert action["actionId"] == "source-zoom_meeting-meeting-1-meeting-002"
    assert action["actionType"] == "SCHEDULE_MEETING"
    assert action["proposedByAgent"] == {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS"}
    assert action["payload"]["startsAt"] == "2026-09-15T09:00:00.000Z"
    assert action["payload"]["timezone"] == "Asia/Dhaka"
    assert action["payload"]["durationMinutes"] == 30
    assert action.get("clarificationQuestions") is None


def test_refine_action_rejects_when_no_action_id_or_proposal_id_is_sent(monkeypatch):
    # Not exercised (rejected before it'd be used) but still resolved by FastAPI.
    app.dependency_overrides[get_llm_client] = lambda: ScriptedLLM([])
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/actions/refine",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "requestId": "source-zoom_meeting-meeting-1",
            "proposal": {
                "requestId": "source-zoom_meeting-meeting-1",
                "actionType": "SCHEDULE_MEETING",
                "proposedByAgent": {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS"},
                "payload": {"platform": "ZOOM", "title": "Project follow-up meeting"},
                "clarificationQuestions": [],
                "clarificationAnswers": {},
            },
            "clarification": {"questionId": "meeting-start-time", "answer": "3:00 PM"},
        },
    )

    assert response.status_code == 422


def test_refine_action_asks_again_when_the_answer_is_still_incomplete(monkeypatch):
    llm = ScriptedLLM(
        [
            LLMTurn(
                content=None,
                tool_calls=[
                    tool_call(
                        "resolve_action_clarification",
                        {
                            "payload_updates": {},
                            "resolved": False,
                            "clarification_questions": [
                                {"id": "meeting-start-date", "field": "startsAt", "question": "What date should the meeting take place?", "inputType": "DATE", "required": True}
                            ],
                        },
                    )
                ],
            )
        ]
    )
    app.dependency_overrides[get_llm_client] = lambda: llm
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    response = TestClient(app).post(
        "/api/v1/ai/actions/refine",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "requestId": "source-zoom_meeting-meeting-1",
            "proposal": {
                "actionId": "source-zoom_meeting-meeting-1-meeting-001",
                "requestId": "source-zoom_meeting-meeting-1",
                "actionType": "SCHEDULE_MEETING",
                "proposedByAgent": {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS"},
                "payload": {"platform": "ZOOM", "title": "Project follow-up meeting", "timezone": "Asia/Dhaka"},
                "clarificationQuestions": [
                    {"id": "meeting-start-time", "field": "startsAt", "question": "What time should the meeting start?", "inputType": "TIME", "required": True}
                ],
                "clarificationAnswers": {},
            },
            "clarification": {"questionId": "meeting-start-time", "answer": "3:00 PM"},
        },
    )

    assert response.status_code == 200
    action = response.json()["action"]
    assert action["payload"].get("startsAt") is None
    assert action["clarificationQuestions"][0]["field"] == "startsAt"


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


def test_agent_catalog_event_upserts_and_then_routes_to_the_new_agent(monkeypatch, tmp_path):
    catalog = AgentCatalogStore(tmp_path / "agent_catalog.json")
    app.dependency_overrides[get_agent_catalog] = lambda: catalog
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    client = TestClient(app)

    response = client.post(
        "/api/v1/ai/agents/events",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "schemaVersion": "1.0",
            "eventId": "agent-66cc9bdfa847ea856c7b41a1-v3",
            "eventType": "AGENT_UPSERTED",
            "organizationId": "org-1",
            "agent": {
                "id": "66cc9bdfa847ea856c7b41a1",
                "name": "Layla",
                "type": "OPERATIONS",
                "status": "ACTIVE",
                "version": 3,
            },
            "occurredAt": "2026-09-12T10:00:00.000Z",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"eventId": "agent-66cc9bdfa847ea856c7b41a1-v3", "accepted": True}
    active = catalog.get_active_agent("org-1", "OPERATIONS")
    assert active is not None and active.name == "Layla" and active.version == 3


def test_agent_catalog_event_disable_excludes_the_agent_from_routing(monkeypatch, tmp_path):
    catalog = _seeded_catalog(tmp_path)  # version 1, ACTIVE
    app.dependency_overrides[get_agent_catalog] = lambda: catalog
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    client = TestClient(app)

    response = client.post(
        "/api/v1/ai/agents/events",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "eventId": "agent-66cc9bdfa847ea856c7b41a1-v2",
            "eventType": "AGENT_DISABLED",
            "organizationId": "org-1",
            "agent": {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS", "status": "DISABLED", "version": 2},
        },
    )

    assert response.status_code == 200
    assert catalog.get_active_agent("org-1", "OPERATIONS") is None
    # Retained for identity/history, just excluded from routing.
    assert catalog.all_for_organization("org-1")[0].status == "DISABLED"


def test_agent_catalog_event_ignores_a_stale_version_but_still_accepts(monkeypatch, tmp_path):
    catalog = _seeded_catalog(tmp_path)  # version 1, ACTIVE
    app.dependency_overrides[get_agent_catalog] = lambda: catalog
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    client = TestClient(app)

    response = client.post(
        "/api/v1/ai/agents/events",
        headers={"x-ai-actions-secret": "gateway-secret"},
        json={
            "eventId": "agent-66cc9bdfa847ea856c7b41a1-stale",
            "eventType": "AGENT_DISABLED",
            "organizationId": "org-1",
            "agent": {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS", "status": "DISABLED", "version": 1},
        },
    )

    assert response.status_code == 200
    assert response.json()["accepted"] is True
    # version 1 <= currently-applied version 1 - ignored, agent stays ACTIVE.
    assert catalog.get_active_agent("org-1", "OPERATIONS") is not None


def test_agent_catalog_event_requires_service_credential():
    response = TestClient(app).post("/api/v1/ai/agents/events", json={})
    assert response.status_code in {401, 503}
