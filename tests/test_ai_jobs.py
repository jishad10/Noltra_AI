"""Main Backend <-> AI Backend integration contract (analyze-source, refine, agent events).

Test names reference the contract's §13 acceptance tests (AT-n) where they apply.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.deps import get_agent_catalog, get_analysis_cache, get_llm_client
from app.main import app
from src.agent_catalog import AgentCatalogEntry, AgentCatalogError, AgentCatalogStore
from src.config import settings
from src.idempotency import ResponseCache
from src.llm import LLMTurn

from .conftest import auth_headers
from .fakes import ScriptedLLM, tool_call

SECRET = {"x-ai-actions-secret": "gateway-secret"}
LAYLA = {"id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS"}
MEET_ID = "6aa8cd0bfbd336c941c82f89"
MEET_JOB_ID = f"source-google_meet-{MEET_ID}"


def _catalog(tmp_path, *entries: AgentCatalogEntry) -> AgentCatalogStore:
    store = AgentCatalogStore(tmp_path / "agent_catalog.json")
    for entry in entries or (AgentCatalogEntry(id=LAYLA["id"], organization_id=None, name="Layla", type="OPERATIONS", status="ACTIVE", version=3),):
        store.apply_event(f"seed-{entry.id}", entry)
    return store


def _analysis(actions: list[dict], **overrides) -> LLMTurn:
    args = {
        "actions": actions,
        "summary": "The speaker requested a quotation and a follow-up meeting.",
        "overall_confidence": 0.89,
        "sentiment": {"positive": 35, "neutral": 60, "negative": 5},
        "customer_health_score": 78,
        "customer_risk_level": "LOW",
        "pattern_detection": {"follow_up_requests": 90},
        "classified_segments": [{"category": "ACTION_ITEM", "text": "First of all, send the quotation.", "speaker": "Business", "confidence": 0.94}],
        **overrides,
    }
    return LLMTurn(content=None, tool_calls=[tool_call("submit_source_analysis", args)])


def _meet_job(transcript: str = "First of all, send the quotation. Meeting September 16th with Hassan.", **context) -> dict:
    return {
        "schemaVersion": "1.0",
        "jobId": MEET_JOB_ID,
        "idempotencyKey": MEET_JOB_ID,
        "organizationId": "6a7d637faaab59e0624cde06",
        "source": {"type": "GOOGLE_MEET", "id": MEET_ID},
        "context": {
            "organizationId": "6a7d637faaab59e0624cde06",
            "source": {"type": "GOOGLE_MEET", "id": MEET_ID},
            "occurredAt": "2026-09-15T04:47:47.087Z",
            "meeting": {"platform": "GOOGLE_MEET", "participants": ["Business"], "transcriptAvailable": True},
            "transcript": {"text": transcript, "segments": [], "wordCount": 101, "languageCode": "auto"},
            "organization": {"organizationId": "6a7d637faaab59e0624cde06", "name": "Example Business", "timezone": "UTC"},
            "requester": {"userId": "6a7d637faaab59e0624cde08", "name": "Example Owner"},
            "effectiveTimezone": "UTC",
            **context,
        },
        "generatedAt": "2026-09-15T04:48:22.573Z",
    }


class Service:
    def __init__(self, tmp_path) -> None:
        self.catalog = _catalog(tmp_path)
        self.cache = ResponseCache(tmp_path / "analysis_cache.json")
        self.llm = ScriptedLLM([])
        self.client = TestClient(app)
        app.dependency_overrides[get_agent_catalog] = lambda: self.catalog
        app.dependency_overrides[get_analysis_cache] = lambda: self.cache
        app.dependency_overrides[get_llm_client] = lambda: self.llm

    def script(self, *turns: LLMTurn) -> ScriptedLLM:
        self.llm.script.extend(turns)
        return self.llm

    def analyze(self, job: dict, headers: dict | None = None):
        return self.client.post("/api/v1/ai/jobs/analyze-source", headers=SECRET if headers is None else headers, json=job)

    def refine(self, body: dict, headers: dict | None = None):
        return self.client.post("/api/v1/ai/actions/refine", headers=SECRET if headers is None else headers, json=body)

    def event(self, body: dict, headers: dict | None = None):
        return self.client.post("/api/v1/ai/agents/events", headers=SECRET if headers is None else headers, json=body)


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    yield Service(tmp_path)
    app.dependency_overrides.clear()


QUOTATION_TASK = {
    "action_type": "CREATE_TASK",
    "agent_type": "OPERATIONS",
    "title": "Send the project quotation",
    "details": "Prepare and send the quotation discussed in the meeting.",
    "priority": "HIGH",
    "tags": ["quotation", "follow-up"],
    "confidence": 0.92,
    "evidence": ["First of all, send the quotation."],
}
HASSAN_MEETING = {
    "action_type": "SCHEDULE_MEETING",
    "agent_type": "OPERATIONS",
    "title": "Project discussion with Hassan",
    "details": "Discuss the project timeline, pricing, scope, and quotation.",
    "start": {"local_date": "2026-09-16"},
    "duration_minutes": 60,
    "invitees_without_email": ["Hassan"],
    "confidence": 0.86,
    "evidence": ["Meeting September 16th with Hassan."],
}


# ---------------------------------------------------------------------------
# analyze-source
# ---------------------------------------------------------------------------


def test_analyze_source_matches_the_contract_example(service):
    """AT-3, AT-5, AT-8, AT-9."""
    service.script(_analysis([QUOTATION_TASK, HASSAN_MEETING]))

    response = service.analyze(_meet_job())

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"requestId", "source", "actions", "analysis"}
    assert body["requestId"] == MEET_JOB_ID
    assert body["source"] == {"type": "GOOGLE_MEET", "id": MEET_ID}

    task, meeting = body["actions"]
    assert task == {
        "actionId": "task-001",
        "actionType": "CREATE_TASK",
        "proposedByAgent": LAYLA,
        "payload": {
            "title": "Send the project quotation",
            "description": "Prepare and send the quotation discussed in the meeting.",
            "priority": "HIGH",
            "tags": ["quotation", "follow-up"],
        },
        "confidence": 0.92,
        "evidence": [{"text": "First of all, send the quotation."}],
        "clarificationQuestions": [],
    }
    assert meeting["actionId"] == "meeting-001"
    assert meeting["actionType"] == "SCHEDULE_MEETING"
    assert meeting["payload"] == {
        "platform": "GOOGLE_MEET",
        "title": "Project discussion with Hassan",
        "agenda": "Discuss the project timeline, pricing, scope, and quotation.",
        "durationMinutes": 60,
        "timezone": "UTC",
        "sendBot": True,
    }
    assert meeting["clarificationQuestions"] == [
        {"id": "meeting-start-time", "field": "startsAt", "question": "What time on September 16, 2026 should the meeting start?", "inputType": "datetime", "required": True},
        {"id": "invitee-email-hassan", "field": "invitees", "question": "What email address should be used to invite Hassan?", "inputType": "email", "required": True},
    ]

    analysis = body["analysis"]
    assert analysis["sentimentAnalysis"]["score"] == {"positive": 35.0, "neutral": 60.0, "negative": 5.0}
    assert analysis["customerIntelligence"] == {"healthScore": 78.0, "riskLevel": "LOW"}
    assert analysis["patternDetection"] == {"followUpRequests": 90.0}
    assert analysis["classifiedSegments"][0]["id"] == "segment-001"
    assert analysis["overallConfidence"] == 0.89


def test_stated_time_and_timezone_resolve_to_the_same_utc_day(service):
    """AT-13: 3:00 PM Asia/Dhaka on 2026-09-16 is 09:00Z that day, even when the
    effective timezone is UTC - an explicit source timezone wins for that action."""
    meeting = {**HASSAN_MEETING, "start": {"local_date": "2026-09-16", "local_time": "15:00", "timezone": "Asia/Dhaka"}, "invitees_without_email": [], "invitee_emails": ["Hassan@Example.com", "hassan@example.com"]}
    service.script(_analysis([meeting]))

    (action,) = service.analyze(_meet_job()).json()["actions"]

    assert action["payload"]["startsAt"] == "2026-09-16T09:00:00.000Z"
    assert action["payload"]["timezone"] == "Asia/Dhaka"
    assert action["payload"]["invitees"] == ["hassan@example.com"]
    assert action["clarificationQuestions"] == []


def test_effective_timezone_is_used_when_the_source_names_none(service):
    meeting = {**HASSAN_MEETING, "start": {"local_date": "2026-09-16", "local_time": "15:00"}, "invitees_without_email": []}
    service.script(_analysis([meeting]))

    (action,) = service.analyze(_meet_job(effectiveTimezone="Asia/Dhaka")).json()["actions"]

    assert action["payload"]["startsAt"] == "2026-09-16T09:00:00.000Z"
    assert action["payload"]["timezone"] == "Asia/Dhaka"


def test_an_elapsed_meeting_time_becomes_a_question(service):
    meeting = {**HASSAN_MEETING, "start": {"local_date": "2026-09-14", "local_time": "15:00"}, "invitees_without_email": []}
    service.script(_analysis([meeting]))

    (action,) = service.analyze(_meet_job()).json()["actions"]

    assert "startsAt" not in action["payload"]
    assert [q["field"] for q in action["clarificationQuestions"]] == ["startsAt"]


def test_no_action_source_still_returns_the_required_analysis(service):
    """AT-4."""
    service.script(_analysis([], overall_confidence=None, sentiment={"positive": 70, "neutral": 20, "negative": 20}))

    body = service.analyze(_meet_job("Thanks everyone, that's all for today.")).json()

    assert body["actions"] == []
    score = body["analysis"]["sentimentAnalysis"]["score"]
    assert abs(sum(score.values()) - 100) <= 0.01
    assert "overallConfidence" not in body["analysis"]


def test_empty_transcript_is_a_no_action_result_without_calling_the_model(service):
    job = _meet_job()
    job["context"]["transcript"] = {"text": "", "segments": []}

    body = service.analyze(job).json()

    assert body["actions"] == []
    assert body["analysis"]["sentimentAnalysis"]["score"] == {"positive": 0.0, "neutral": 100.0, "negative": 0.0}
    assert service.llm.calls == []


def test_repeating_the_same_request_replays_the_first_response(service):
    """AT-6: one model call, byte-identical responses."""
    service.script(_analysis([QUOTATION_TASK, HASSAN_MEETING]))

    first = service.analyze(_meet_job())
    second = service.analyze(_meet_job())

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(service.llm.calls) == 1


def test_user_message_context_is_analyzed_without_a_transcript(service):
    service.script(_analysis([{**QUOTATION_TASK, "title": "Send the quotation", "due": {"local_date": "2026-09-16"}}]))
    job = {
        "schemaVersion": "1.0",
        "jobId": "source-user_message-66cc9bdfa847ea856c7b41d4",
        "idempotencyKey": "source-user_message-66cc9bdfa847ea856c7b41d4",
        "organizationId": "org-1",
        "source": {"type": "USER_MESSAGE", "id": "66cc9bdfa847ea856c7b41d4"},
        "context": {
            "occurredAt": "2026-09-15T09:00:00.000Z",
            "effectiveTimezone": "Asia/Dhaka",
            "conversationId": "66cc9bdfa847ea856c7b41c0",
            "latestMessageId": "66cc9bdfa847ea856c7b41d4",
            "message": {"id": "66cc9bdfa847ea856c7b41d4", "senderType": "USER", "type": "TEXT", "content": "Create a task to send the quotation tomorrow", "processingStatus": "PENDING", "createdAt": "2026-09-15T09:00:00.000Z"},
            "conversation": {"id": "66cc9bdfa847ea856c7b41c0", "title": "New Chat", "totalMessageCount": 3, "history": [{"id": "m-1", "senderType": "USER", "content": "Hi", "createdAt": "2026-09-15T08:59:00.000Z"}]},
            "attachments": [{"fileName": "brief.pdf", "mimeType": "application/pdf", "downloadUrl": "https://files.example/secret-link", "extractedText": "Quotation for 20 units."}],
            "pendingProposals": [{"proposalId": "x:meeting-001", "actionType": "SCHEDULE_MEETING", "status": "PENDING", "payload": {"title": "Kickoff"}}],
        },
    }

    response = service.analyze(job)

    assert response.status_code == 200
    (action,) = response.json()["actions"]
    # Date-only due date = end of that local day: 23:59:59 Asia/Dhaka is 17:59:59Z.
    assert action["payload"]["dueDate"] == "2026-09-16T17:59:59.000Z"
    prompt = service.llm.calls[0]["messages"][0]["content"]
    assert "LATEST USER MESSAGE" in prompt and "Create a task to send the quotation tomorrow" in prompt
    assert "Quotation for 20 units." in prompt and "Kickoff" in prompt
    assert "secret-link" not in prompt
    assert "2026-09-15" in prompt  # the deterministic local reference date


def test_meeting_platform_is_asked_when_the_source_does_not_imply_one(service):
    meeting = {**HASSAN_MEETING, "start": {"local_date": "2026-09-16", "local_time": "15:00"}, "invitees_without_email": []}
    service.script(_analysis([meeting]))
    job = _meet_job()
    job["source"] = job["context"]["source"] = {"type": "CALL_TRANSCRIPT", "id": "call-1"}
    job["jobId"] = job["idempotencyKey"] = "source-call_transcript-call-1"
    job["context"].pop("meeting")

    (action,) = service.analyze(job).json()["actions"]

    assert "platform" not in action["payload"]
    assert [q["field"] for q in action["clarificationQuestions"]] == ["platform"]


def test_a_display_name_in_invitee_emails_becomes_a_question(service):
    meeting = {**HASSAN_MEETING, "start": {"local_date": "2026-09-16", "local_time": "15:00"}, "invitee_emails": ["Hassan", "saurav sarkar", "hassan@example.com"], "invitees_without_email": []}
    service.script(_analysis([meeting]))

    (action,) = service.analyze(_meet_job()).json()["actions"]

    assert action["payload"]["invitees"] == ["hassan@example.com"]
    assert [q["id"] for q in action["clarificationQuestions"]] == ["invitee-email-hassan", "invitee-email-saurav-sarkar"]


def test_out_of_range_payload_values_are_dropped_not_sent(service):
    meeting = {**HASSAN_MEETING, "start": {"local_date": "2026-09-16", "local_time": "15:00", "timezone": "Dhaka"}, "duration_minutes": 5000, "invitees_without_email": []}
    service.script(_analysis([meeting]))

    (action,) = service.analyze(_meet_job(effectiveTimezone="Asia/Dhaka")).json()["actions"]

    assert "durationMinutes" not in action["payload"]
    assert action["payload"]["timezone"] == "Asia/Dhaka"  # invalid "Dhaka" ignored for the effective zone


def test_actions_fall_back_to_a_chief_of_staff_agent_and_skip_disabled_ones(service, tmp_path):
    service.catalog = _catalog(
        tmp_path / "c2",
        AgentCatalogEntry(id="000000000000000000000001", organization_id=None, name="Old Sales", type="SALES", status="DISABLED", version=2),
        AgentCatalogEntry(id="000000000000000000000002", organization_id=None, name="Laura", type="CHIEF_OF_STAFF", status="ACTIVE", version=1),
    )
    service.script(_analysis([{**QUOTATION_TASK, "agent_type": "SALES"}]))

    (action,) = service.analyze(_meet_job()).json()["actions"]

    assert action["proposedByAgent"] == {"id": "000000000000000000000002", "name": "Laura", "type": "CHIEF_OF_STAFF"}


def test_explicit_google_meeting_is_recovered_when_the_model_omits_it(service):
    service.catalog = _catalog(service.catalog._path.parent / "c3")
    service.script(_analysis([]))
    job = _meet_job("Business: Join a meeting to discuss our project on September 15 at 3pm in Asia Dhaka.", occurredAt="2026-09-14T06:06:54.585Z", effectiveTimezone="Asia/Dhaka")

    (action,) = service.analyze(job).json()["actions"]

    assert action["actionType"] == "SCHEDULE_MEETING"
    assert action["payload"]["startsAt"] == "2026-09-15T09:00:00.000Z"
    assert action["payload"]["timezone"] == "Asia/Dhaka"


def test_catalog_sync_failure_is_a_retryable_503_not_empty_actions(service, monkeypatch, tmp_path):
    """Contract §5.1 / §12 last row."""
    service.catalog = AgentCatalogStore(tmp_path / "empty.json")

    async def failing_sync(catalog):
        raise AgentCatalogError("connection refused")

    monkeypatch.setattr("app.routers.ai_jobs.fetch_and_reconcile", failing_sync)

    response = service.analyze(_meet_job())

    assert response.status_code == 503
    assert "Could not synchronize the agent catalog" in response.json()["detail"]
    assert service.llm.calls == []


def test_a_catalog_that_was_never_reconciled_is_synced_before_analysis(service, monkeypatch):
    service.catalog.ready = False
    synced = []

    async def sync(catalog):
        catalog.reconcile([AgentCatalogEntry(id=LAYLA["id"], organization_id=None, name="Layla", type="OPERATIONS", status="ACTIVE", version=3)])
        synced.append(True)
        return 1

    monkeypatch.setattr("app.routers.ai_jobs.fetch_and_reconcile", sync)
    service.script(_analysis([QUOTATION_TASK]))

    response = service.analyze(_meet_job())

    assert response.status_code == 200 and synced == [True]


def test_model_failure_is_a_retryable_502(service):
    service.script(LLMTurn(content="no tool call", tool_calls=[]))
    assert service.analyze(_meet_job()).status_code == 502


def test_contract_routes_accept_only_the_shared_secret(service):
    assert service.analyze(_meet_job(), headers={}).status_code == 401
    assert service.analyze(_meet_job(), headers={"x-ai-actions-secret": "wrong"}).status_code == 403
    assert service.analyze(_meet_job(), headers=auth_headers()).status_code == 401
    assert service.refine({}, headers=auth_headers()).status_code == 401
    assert service.event({}, headers=auth_headers()).status_code == 401


# ---------------------------------------------------------------------------
# refine
# ---------------------------------------------------------------------------


def _refine_body(*, payload: dict, questions: list[dict], answers: dict, clarification: dict, agent: dict = LAYLA) -> dict:
    return {
        "requestId": MEET_JOB_ID,
        "proposal": {
            "id": "66dd9bdfa847ea856c7b41d2",
            "schemaVersion": "1.0",
            "proposalId": f"{MEET_JOB_ID}:meeting-hassan-001",
            "requestId": MEET_JOB_ID,
            "actionType": "SCHEDULE_MEETING",
            "proposedByAgent": agent,
            "source": {"type": "GOOGLE_MEET", "id": MEET_ID},
            "payload": payload,
            "clarificationQuestions": questions,
            "clarificationAnswers": answers,
            "revision": 1,
            "status": "ANALYZING",
        },
        "clarification": clarification,
    }


TIME_Q = {"id": "meeting-start-time", "field": "startsAt", "question": "What time should the meeting start?", "inputType": "datetime", "required": True}
EMAIL_Q = {"id": "hassan-email", "field": "invitees", "question": "What email address should be used to invite Hassan?", "inputType": "email", "required": True}
MEETING_PAYLOAD = {"platform": "GOOGLE_MEET", "title": "Project discussion with Hassan", "timezone": "UTC", "durationMinutes": 60, "sendBot": True}


@pytest.fixture
def before_the_meeting(monkeypatch):
    monkeypatch.setattr("src.action_refinement._utcnow", lambda: datetime(2026, 9, 15, 5, 0, tzinfo=timezone.utc))


def test_partial_refinement_resolves_the_time_and_keeps_the_email_question(service, before_the_meeting):
    """AT-10, AT-11, AT-13 - the contract §8.2/§8.3 example."""
    answer = "2026-09-16 at 3:00 PM Asia/Dhaka"
    service.script(LLMTurn(content=None, tool_calls=[tool_call("resolve_action_clarification", {
        "payload_updates": {"title": "Something else entirely"},
        "date_time_resolution": {"field": "startsAt", "local_date": "2026-09-16", "local_time": "15:00", "timezone": "Asia/Dhaka"},
        "resolved": True,
        "clarification_questions": [],
    })]))

    response = service.refine(_refine_body(payload=MEETING_PAYLOAD, questions=[TIME_Q, EMAIL_Q], answers={"meeting-start-time": answer}, clarification={"questionId": "meeting-start-time", "answer": answer}))

    assert response.status_code == 200
    action = response.json()["action"]
    assert action["actionId"] == "meeting-hassan-001"
    assert action["actionType"] == "SCHEDULE_MEETING"
    assert action["proposedByAgent"] == LAYLA
    assert action["payload"] == {
        "platform": "GOOGLE_MEET",
        "title": "Project discussion with Hassan",  # an un-asked field is never overwritten
        "startsAt": "2026-09-16T09:00:00.000Z",
        "timezone": "Asia/Dhaka",
        "durationMinutes": 60,
        "sendBot": True,
    }
    assert action["clarificationQuestions"] == [EMAIL_Q]


def test_final_refinement_returns_the_whole_payload_with_no_questions(service, before_the_meeting):
    """AT-12. An email answer needs no model call."""
    payload = {**MEETING_PAYLOAD, "startsAt": "2026-09-16T09:00:00.000Z", "timezone": "Asia/Dhaka"}
    answers = {"meeting-start-time": "2026-09-16 at 3:00 PM Asia/Dhaka", "hassan-email": "It's Hassan@Example.com"}

    response = service.refine(_refine_body(payload=payload, questions=[TIME_Q, EMAIL_Q], answers=answers, clarification={"questionId": "hassan-email", "answer": "It's Hassan@Example.com"}))

    action = response.json()["action"]
    assert action["payload"] == {**payload, "invitees": ["hassan@example.com"]}
    assert action["clarificationQuestions"] == []
    assert service.llm.calls == []


def test_an_absolute_iso_answer_resolves_without_the_model(service, before_the_meeting):
    response = service.refine(_refine_body(payload=MEETING_PAYLOAD, questions=[TIME_Q], answers={}, clarification={"questionId": "meeting-start-time", "answer": "2026-09-16T15:00:00+06:00"}))

    action = response.json()["action"]
    assert action["payload"]["startsAt"] == "2026-09-16T09:00:00.000Z"
    assert action["clarificationQuestions"] == []


def test_an_incomplete_answer_asks_the_same_question_again(service, before_the_meeting):
    service.script(LLMTurn(content=None, tool_calls=[tool_call("resolve_action_clarification", {
        "payload_updates": {},
        "resolved": False,
        "clarification_questions": [{"id": "meeting-start-date", "field": "startsAt", "question": "Which date?", "inputType": "DATE"}],
    })]))

    action = service.refine(_refine_body(payload=MEETING_PAYLOAD, questions=[TIME_Q, EMAIL_Q], answers={}, clarification={"questionId": "meeting-start-time", "answer": "3:00 PM"})).json()["action"]

    assert "startsAt" not in action["payload"]
    assert [q["id"] for q in action["clarificationQuestions"]] == ["meeting-start-time", "hassan-email"]


def test_an_elapsed_start_is_asked_again(service, monkeypatch):
    monkeypatch.setattr("src.action_refinement._utcnow", lambda: datetime(2026, 9, 17, tzinfo=timezone.utc))

    action = service.refine(_refine_body(payload=MEETING_PAYLOAD, questions=[TIME_Q], answers={}, clarification={"questionId": "meeting-start-time", "answer": "2026-09-16T09:00:00Z"})).json()["action"]

    assert "startsAt" not in action["payload"]
    assert [q["field"] for q in action["clarificationQuestions"]] == ["startsAt"]


def test_refine_preserves_a_chief_of_staff_agent_snapshot_even_if_it_is_not_in_the_catalog(service, before_the_meeting):
    laura = {"id": "000000000000000000000002", "name": "Laura", "type": "CHIEF_OF_STAFF"}

    action = service.refine(_refine_body(payload=MEETING_PAYLOAD, questions=[TIME_Q], answers={}, clarification={"questionId": "meeting-start-time", "answer": "2026-09-16T09:00:00Z"}, agent=laura)).json()["action"]

    assert action["proposedByAgent"] == laura


def test_action_id_is_the_exact_suffix_after_the_request_id_prefix(service, before_the_meeting):
    body = _refine_body(payload=MEETING_PAYLOAD, questions=[TIME_Q], answers={}, clarification={"questionId": "meeting-start-time", "answer": "2026-09-16T09:00:00Z"})
    body["proposal"]["proposalId"] = f"{MEET_JOB_ID}:meeting:with:colons"

    assert service.refine(body).json()["action"]["actionId"] == "meeting:with:colons"

    body["proposal"]["proposalId"] = "unrelated-proposal-id"
    assert service.refine(body).status_code == 422


# ---------------------------------------------------------------------------
# agent events
# ---------------------------------------------------------------------------


def _event(event_type: str, version: int, status: str | None, *, agent_type: str = "OPERATIONS") -> dict:
    agent = {"id": LAYLA["id"], "name": "Layla", "imageUrl": "https://cdn.example.com/agents/layla.png", "type": agent_type, "version": version}
    if status:
        agent["status"] = status
    return {"schemaVersion": "1.0", "eventId": f"agent-{LAYLA['id']}-v{version}", "eventType": event_type, "agent": agent, "occurredAt": "2026-09-15T08:05:00.000Z"}


def test_contract_agent_disabled_event_without_organization_id(service):
    """AT-2, contract §5.2 example body verbatim."""
    response = service.event(_event("AGENT_DISABLED", 4, "DISABLED"))

    assert response.status_code == 200
    assert response.json() == {"eventId": f"agent-{LAYLA['id']}-v4", "accepted": True}
    assert service.catalog.get_any_active_agent("any-org") is None
    assert service.catalog.all_for_organization("any-org")[0].status == "DISABLED"


def test_duplicate_and_stale_events_are_accepted_no_ops(service):
    assert service.event(_event("AGENT_DISABLED", 4, "DISABLED")).json()["accepted"] is True
    assert service.event(_event("AGENT_DISABLED", 4, "DISABLED")).json() == {"eventId": f"agent-{LAYLA['id']}-v4", "accepted": True}
    stale = _event("AGENT_ACTIVATED", 2, "ACTIVE")
    assert service.event(stale).json() == {"eventId": stale["eventId"], "accepted": True}
    assert service.catalog.get_any_active_agent(None) is None


def test_event_status_is_derived_from_event_type_and_chief_of_staff_is_allowed(service):
    service.event(_event("AGENT_DISABLED", 4, None))
    assert service.event(_event("AGENT_ACTIVATED", 5, None, agent_type="CHIEF_OF_STAFF")).status_code == 200

    agent = service.catalog.get_active_agent(None, "CHIEF_OF_STAFF")
    assert agent is not None and agent.version == 5
    assert service.event(_event("AGENT_UPSERTED", 6, None)).status_code == 422


# ---------------------------------------------------------------------------
# Summary as bullet points
# ---------------------------------------------------------------------------


def test_the_summary_is_a_text_summary_then_bullet_points(service):
    points = [
        "Hassan asked for the project quotation first.",
        "- A follow-up meeting is planned for September 16.",  # a stray dash is not kept
        "Pricing and scope are still open.",
        "Pricing and scope are still open.",  # duplicate dropped
    ]
    service.script(_analysis([], summary=None, text_summary="Hassan and the team discussed the project quotation.", summary_points=points))

    response = service.analyze(_meet_job())

    assert response.status_code == 200, response.text
    assert response.json()["analysis"]["summary"] == {
        "text_summary": "Hassan and the team discussed the project quotation.",
        "bullet_point": [
            "Hassan asked for the project quotation first.",
            "A follow-up meeting is planned for September 16.",
            "Pricing and scope are still open.",
        ],
    }
    tool = service.llm.calls[0]["tools"][0]["function"]["parameters"]
    assert {"text_summary", "summary_points"} <= set(tool["required"]) and "summary" not in tool["properties"]


def test_a_paragraph_only_summary_fills_both_halves(service):
    service.script(_analysis([], summary="Hassan wants the quotation. The meeting is on Sept. 16 at 3 p.m. Budget is approved!"))

    summary = service.analyze(_meet_job()).json()["analysis"]["summary"]

    assert summary == {
        "text_summary": "Hassan wants the quotation. The meeting is on Sept. 16 at 3 p.m. Budget is approved!",
        "bullet_point": ["Hassan wants the quotation.", "The meeting is on Sept. 16 at 3 p.m.", "Budget is approved!"],
    }


def test_points_without_a_text_summary_still_get_one(service):
    service.script(_analysis([], summary=None, summary_points=["Quotation requested", "Meeting on Sept. 16."]))

    summary = service.analyze(_meet_job()).json()["analysis"]["summary"]

    assert summary == {"text_summary": "Quotation requested. Meeting on Sept. 16.", "bullet_point": ["Quotation requested", "Meeting on Sept. 16."]}


def test_an_empty_source_summary_keeps_the_same_shape(service):
    body = service.analyze(_meet_job(transcript="")).json()

    assert body["analysis"]["summary"] == {"text_summary": "The source contained no analyzable content.", "bullet_point": []}
