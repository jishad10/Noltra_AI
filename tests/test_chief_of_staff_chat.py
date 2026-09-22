"""analyze-source `assistantMessage` for USER_MESSAGE (AI Chief of Staff contract §2),
the Asia/Dhaka relative-date boundary, and refinement of a chat-created proposal."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.deps import get_agent_catalog, get_analysis_cache, get_llm_client
from app.main import app
from app.schemas import SourceAnalysisJobResponse
from src.agent_catalog import AgentCatalogEntry, AgentCatalogStore
from src.assistant_reply import has_execution_claim, remove_execution_claims
from src.config import settings
from src.idempotency import ResponseCache
from src.llm import LLMTurn

from . import cos_fixtures as fx
from .fakes import ScriptedLLM

SECRET = {"x-ai-actions-secret": "gateway-secret"}
ACTIONABLE_JOB_ID = f"source-user_message-{fx.ACTIONABLE_MESSAGE_ID}"


class Service:
    def __init__(self, tmp_path, *entries: AgentCatalogEntry) -> None:
        self.catalog = AgentCatalogStore(tmp_path / "agent_catalog.json")
        for entry in entries or (fx.LAYLA_ENTRY,):
            self.catalog.apply_event(f"seed-{entry.id}", entry)
        self.cache = ResponseCache(tmp_path / "analysis_cache.json")
        self.llm = ScriptedLLM([])
        self.client = TestClient(app)
        app.dependency_overrides[get_agent_catalog] = lambda: self.catalog
        app.dependency_overrides[get_analysis_cache] = lambda: self.cache
        app.dependency_overrides[get_llm_client] = lambda: self.llm

    def analyze(self, job: dict, *turns: LLMTurn):
        self.llm.script.extend(turns)
        return self.client.post("/api/v1/ai/jobs/analyze-source", headers=SECRET, json=job)


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    yield Service(tmp_path)
    app.dependency_overrides.clear()


def test_non_actionable_message_returns_one_reply_no_actions_and_a_full_analysis(service):
    """Checklist 1 and 5: a normal chat reply, `actions: []`, UNKNOWN risk with the neutral
    compatibility health score (the model's 72 is not passed through as a finding)."""
    response = service.analyze(fx.chat_job(), fx.chat_turn())

    assert response.status_code == 200
    body = response.json()
    assert list(body) == ["requestId", "source", "assistantMessage", "actions", "analysis"]
    assert body["requestId"] == f"source-user_message-{fx.CHAT_MESSAGE_ID}"
    assert body["source"] == {"type": "USER_MESSAGE", "id": fx.CHAT_MESSAGE_ID}
    assert body["actions"] == []
    reply = body["assistantMessage"]
    assert reply["responseId"] == f"source-user_message-{fx.CHAT_MESSAGE_ID}:reply:v1"
    assert reply["agent"] == fx.LAYLA
    assert "no CRM or sales records were included" in reply["content"]
    assert "proposal" not in reply["content"]
    assert body["analysis"] == {
        "summary": "The user asked about the sales pipeline. No sales or CRM data was supplied with the message.",
        "overallConfidence": 0.9,
        "sentimentAnalysis": {"score": {"positive": 20.0, "neutral": 80.0, "negative": 0.0}},
        "customerIntelligence": {"healthScore": 50.0, "riskLevel": "UNKNOWN"},
        "patternDetection": {},
        "classifiedSegments": [],
    }
    prompt = service.llm.calls[0]["messages"][0]["content"]
    assert "ORGANIZATION FACTS: none were supplied" in prompt
    assert "assistant_reply" in service.llm.calls[0]["tools"][0]["function"]["parameters"]["required"]


def test_actionable_message_returns_a_reply_and_fully_populated_actions(service):
    """Checklist 2: reply + CREATE_TASK + SCHEDULE_MEETING in one response. The meeting
    has no invented startsAt or email; the reply repeats the structured questions."""
    body = service.analyze(fx.actionable_job(), fx.actionable_turn()).json()

    task, meeting = body["actions"]
    assert task == {
        "actionId": "task-001",
        "actionType": "CREATE_TASK",
        "proposedByAgent": fx.LAYLA,
        "payload": {"title": "Send the quotation", "priority": "MEDIUM"},
        "confidence": 0.91,
        "evidence": [{"text": "Create a task to send the quotation"}],
        "clarificationQuestions": [],
    }
    assert meeting == {
        "actionId": "meeting-001",
        "actionType": "SCHEDULE_MEETING",
        "proposedByAgent": fx.LAYLA,
        "payload": {"platform": "GOOGLE_MEET", "title": "Google Meet with Hassan", "timezone": "Asia/Dhaka", "durationMinutes": 30, "sendBot": True},
        "confidence": 0.86,
        "evidence": [{"text": "arrange a Google Meet with Hassan tomorrow"}],
        "clarificationQuestions": [fx.MEETING_TIME_Q, fx.HASSAN_EMAIL_Q],
    }
    content = body["assistantMessage"]["content"]
    assert content.startswith("Happy to help with the quotation and the call with Hassan.")
    assert "Task proposal: **Send the quotation**" in content
    assert "Meeting proposal (Google Meet): **Google Meet with Hassan**" in content
    for question in (fx.MEETING_TIME_Q["question"], fx.HASSAN_EMAIL_Q["question"]):
        assert question in content
    assert "Nothing is created or scheduled until you approve each proposal." in content
    assert not has_execution_claim(content)
    assert body["analysis"]["customerIntelligence"] == {"healthScore": 50.0, "riskLevel": "UNKNOWN"}
    assert [s["id"] for s in body["analysis"]["classifiedSegments"]] == ["segment-001", "segment-002"]


def test_retry_replays_the_same_reply_and_ids(service):
    """Checklist 3: one model call, identical body, stable responseId and actionIds."""
    first = service.analyze(fx.actionable_job(), fx.actionable_turn())
    second = service.analyze(fx.actionable_job())

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert second.json()["assistantMessage"]["responseId"] == f"{ACTIONABLE_JOB_ID}:reply:v1"
    assert len(service.llm.calls) == 1


def test_a_meeting_source_never_gets_an_assistant_message(service):
    """Checklist 4 (route) plus the schema guard."""
    job = fx.actionable_job()
    job["source"] = job["context"]["source"] = {"type": "GOOGLE_MEET", "id": "6aa8cd0bfbd336c941c82f89"}
    job["jobId"] = job["idempotencyKey"] = "source-google_meet-6aa8cd0bfbd336c941c82f89"
    job["context"]["transcript"] = {"text": "Please send the quotation.", "segments": []}

    body = service.analyze(job, fx.actionable_turn()).json()

    assert "assistantMessage" not in body
    assert "assistant_reply" not in service.llm.calls[0]["tools"][0]["function"]["parameters"]["properties"]
    with pytest.raises(ValidationError):
        SourceAnalysisJobResponse.model_validate({
            **body, "assistantMessage": {"responseId": "x:reply:v1", "content": "hi", "agent": fx.LAYLA},
        })


def test_execution_claims_are_removed_from_the_reply(service):
    turn = fx.actionable_turn()
    turn.tool_calls[0].arguments["assistant_reply"] = (
        "I've scheduled the meeting with Hassan and the invite was sent. I'll keep an eye on the quotation."
    )

    content = service.analyze(fx.actionable_job(), turn).json()["assistantMessage"]["content"]

    assert "I've scheduled" not in content and "invite was sent" not in content
    assert content.startswith("I'll keep an eye on the quotation.")
    assert not has_execution_claim(content)


def test_claim_filter_keeps_conditional_language():
    text = "Once you approve it, the meeting will be scheduled. I have scheduled it."
    assert remove_execution_claims(text) == "Once you approve it, the meeting will be scheduled."


def test_email_wording_is_unsaved_assistant_text_never_an_action(service):
    turn = fx.analysis_turn(
        actions=[{"action_type": "DRAFT_EMAIL", "agent_type": "SALES", "title": "Email Hassan", "confidence": 0.9}],
        summary="The user asked for follow-up email wording.",
        sentiment={"positive": 10, "neutral": 90, "negative": 0},
        customer_health_score=50,
        customer_risk_level="UNKNOWN",
        pattern_detection={},
        assistant_reply="Here is a short follow-up you could send.",
        email_suggestion={"to_name": "Hassan", "subject": "Quotation follow-up", "body": "Hi Hassan,\n\nThe quotation is on its way.\n\nBest,\nRifat"},
    )

    body = service.analyze(fx.message_job("66cc9bdfa847ea856c7b41d7", "Write a follow-up email to Hassan about the quotation."), turn).json()

    assert body["actions"] == []
    content = body["assistantMessage"]["content"]
    assert "**Suggested email text (unsaved - not created as a Gmail/Outlook draft and not sent):**" in content
    assert "Subject: Quotation follow-up" in content


def test_file_only_message_without_extracted_text_gets_an_honest_limitation(service):
    attachment = {"fileName": "contract.pdf", "mimeType": "application/pdf", "downloadUrl": "https://files.example/signed", "processingStatus": "PENDING"}
    job = fx.message_job("66cc9bdfa847ea856c7b41d8", "", attachments=[attachment])

    body = service.analyze(job).json()

    assert service.llm.calls == []
    assert body["actions"] == []
    assert body["assistantMessage"]["content"].startswith("I received `contract.pdf`, but no extracted text or transcription was supplied")
    assert body["analysis"]["customerIntelligence"] == {"healthScore": 50.0, "riskLevel": "UNKNOWN"}


def test_an_unread_attachment_is_flagged_next_to_a_text_message(service):
    attachment = {"fileName": "scan.png", "mimeType": "image/png", "downloadUrl": "https://files.example/signed"}
    job = fx.message_job("66cc9bdfa847ea856c7b41d9", "Can you check the attached scan?", attachments=[attachment])
    turn = fx.chat_turn()
    turn.tool_calls[0].arguments["assistant_reply"] = "I can't see the scan's contents yet."

    body = service.analyze(job, turn).json()

    prompt = service.llm.calls[0]["messages"][0]["content"]
    assert "ATTACHMENTS WITHOUT READABLE CONTENT" in prompt and "- scan.png" in prompt
    assert "signed" not in prompt
    assert body["assistantMessage"]["content"].endswith(
        "Note: I have not read `scan.png` - no extracted text or transcription was supplied for it. Paste the relevant content if you want me to use it."
    )


def test_supplied_context_facts_are_given_to_the_model(service):
    facts = {"tasks": {"availability": "AVAILABLE", "items": [{"id": "task-fact-1", "sourceType": "TASK", "sourceId": "t1", "capturedAt": "2026-09-18T05:30:00.000Z", "data": {"title": "Review quotation"}}]}}
    service.analyze(fx.message_job("66cc9bdfa847ea856c7b41da", "What tasks do I have?", facts=facts), fx.chat_turn())

    prompt = service.llm.calls[0]["messages"][0]["content"]
    assert "AUTHORIZED ORGANIZATION FACTS" in prompt
    assert "- tasks: AVAILABLE; 1 item(s)" in prompt and "Review quotation" in prompt
    assert "- finance: not supplied (unknown)" in prompt


def test_a_disabled_chief_of_staff_is_never_the_replying_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    disabled = AgentCatalogEntry(id=fx.LAYLA_ID, organization_id=None, name="Layla", type="CHIEF_OF_STAFF", status="DISABLED", version=4)
    omar = AgentCatalogEntry(id="66cc9bdfa847ea856c7b41a2", organization_id=None, name="Omar", type="OPERATIONS", status="ACTIVE", version=1)
    svc = Service(tmp_path, disabled, omar)
    try:
        body = svc.analyze(fx.chat_job(), fx.chat_turn()).json()
    finally:
        app.dependency_overrides.clear()

    assert body["assistantMessage"]["agent"] == {"id": "66cc9bdfa847ea856c7b41a2", "name": "Omar", "type": "OPERATIONS"}


def test_no_reply_and_no_actions_is_a_retryable_failure_not_a_fabricated_reply(service):
    turn = fx.chat_turn()
    del turn.tool_calls[0].arguments["assistant_reply"]

    response = service.analyze(fx.chat_job(), turn)

    assert response.status_code == 502
    assert service.cache.get(f"{fx.ORG_ID}:source-user_message-{fx.CHAT_MESSAGE_ID}") is None


# ---------------------------------------------------------------------------
# Relative dates in Asia/Dhaka (checklist 12)
# ---------------------------------------------------------------------------


def test_due_tomorrow_near_local_midnight_uses_the_local_date(service):
    """2026-09-15T19:30Z is already 2026-09-16 01:30 in Asia/Dhaka. "Due tomorrow" is
    therefore the end of 2026-09-17 local = 2026-09-17T17:59:59Z, even if the model
    resolved "tomorrow" from the UTC date (2026-09-16)."""
    job = fx.message_job("66cc9bdfa847ea856c7b41db", "Create a task to send the quotation, due tomorrow.", occurred_at="2026-09-15T19:30:00.000Z")
    turn = fx.analysis_turn(
        actions=[{
            "action_type": "CREATE_TASK", "agent_type": "OPERATIONS", "title": "Send the quotation", "confidence": 0.9,
            "due": {"local_date": "2026-09-16"}, "evidence": ["send the quotation, due tomorrow"],
        }],
        summary="Quotation task due tomorrow.",
        sentiment={"positive": 0, "neutral": 100, "negative": 0},
        customer_health_score=50,
        customer_risk_level="UNKNOWN",
        pattern_detection={},
        assistant_reply="Sure.",
    )

    (action,) = service.analyze(job, turn).json()["actions"]

    assert action["payload"]["dueDate"] == "2026-09-17T17:59:59.000Z"
    prompt = service.llm.calls[0]["messages"][0]["content"]
    assert "'Today' is local date 2026-09-16; 'tomorrow' is local date 2026-09-17." in prompt


def test_an_explicit_date_in_the_evidence_is_not_overridden(service):
    job = fx.message_job("66cc9bdfa847ea856c7b41dc", "Send the quotation by September 20, not tomorrow.", occurred_at="2026-09-16T04:00:00.000Z")
    turn = fx.analysis_turn(
        actions=[{
            "action_type": "CREATE_TASK", "agent_type": "OPERATIONS", "title": "Send the quotation", "confidence": 0.9,
            "due": {"local_date": "2026-09-20"}, "evidence": ["Send the quotation by September 20, not tomorrow."],
        }],
        summary="s", sentiment={"positive": 0, "neutral": 100, "negative": 0}, customer_health_score=50,
        customer_risk_level="UNKNOWN", pattern_detection={}, assistant_reply="Sure.",
    )

    (action,) = service.analyze(job, turn).json()["actions"]

    assert action["payload"]["dueDate"] == "2026-09-20T17:59:59.000Z"


# ---------------------------------------------------------------------------
# Refinement of the chat-created meeting (checklist 6)
# ---------------------------------------------------------------------------


def test_refining_only_the_time_keeps_identity_and_the_email_question(service, monkeypatch):
    monkeypatch.setattr("src.action_refinement._utcnow", lambda: datetime(2026, 9, 18, 6, 0, tzinfo=timezone.utc))

    response = service.client.post("/api/v1/ai/actions/refine", headers=SECRET, json=fx.refine_request())

    assert response.status_code == 200
    assert response.json() == {
        "action": {
            "actionId": "meeting-001",
            "actionType": "SCHEDULE_MEETING",
            "proposedByAgent": fx.LAYLA,
            "payload": {
                "platform": "GOOGLE_MEET",
                "title": "Google Meet with Hassan",
                "startsAt": "2026-09-19T09:00:00.000Z",
                "durationMinutes": 30,
                "timezone": "Asia/Dhaka",
                "sendBot": True,
            },
            "confidence": response.json()["action"]["confidence"],
            "evidence": [{"text": "arrange a Google Meet with Hassan tomorrow"}],
            "clarificationQuestions": [fx.HASSAN_EMAIL_Q],
        }
    }
    assert service.llm.calls == []
