"""AI Backend Chat contract: POST /api/v1/ai/chat.

Grouped like the contract's §13 acceptance tests: authentication/transport,
identity, normal chat, clarification, task, meeting, history and idempotency,
plus the §11 error contract.
"""

from __future__ import annotations

import asyncio
import copy

import httpx
import pytest
from fastapi.testclient import TestClient

from app.deps import get_backend_context_client, get_chat_history_loader, get_chat_store, get_llm_client
from app.main import app
from src.briefing_idempotency import ChatIdempotencyStore
from src.chat_history import fetch_older_messages
from src.config import settings
from src.llm import LLMRateLimitError, LLMTurn

from .fakes import ScriptedLLM, tool_call

SECRET = {"x-ai-actions-secret": "gateway-secret"}
URL = "/api/v1/ai/chat"
ORG = "6ab750484438958c8b717d1e"
CONVERSATION = "6acc7392c89621797405eb70"
MESSAGE_ID = "6acc73f1c89621797405eb83"
LAURA = {"id": "6aa51d409e98784ad526525a", "name": "Laura", "type": "CHIEF_OF_STAFF"}
HISTORY_PATH = f"/api/v1/ai-internal/organizations/{ORG}/conversations/{CONVERSATION}/messages?limit=50&cursor=older-1"


def _message(id: str, sender: str, content: str, created_at: str, **extra) -> dict:
    return {"id": id, "senderType": sender, "content": content, "createdAt": created_at, **extra}


def _request(content: str = "Schedule a meeting with Amit tomorrow afternoon", **overrides) -> dict:
    message = _message(MESSAGE_ID, "USER", content, "2026-10-17T06:10:00.000Z")
    body = {
        "schemaVersion": "1.0",
        "turnId": f"chat-turn-{MESSAGE_ID}",
        "idempotencyKey": f"chat-turn-{MESSAGE_ID}",
        "organizationId": ORG,
        "requester": {"userId": "6ab750494438958c8b717d20", "name": "Example Organizer"},
        "conversation": {"id": CONVERSATION, "title": "New Chat", "selectedAgent": dict(LAURA)},
        "message": message,
        "recentMessages": [
            _message("6acc73d9c89621797405eb70", "USER", "I need to speak with Amit", "2026-10-17T06:08:00.000Z"),
            _message("6acc73e5c89621797405eb77", "AI", "I can help schedule that meeting.", "2026-10-17T06:08:02.000Z",
                     sourceMessageId="6acc73d9c89621797405eb70", agent=dict(LAURA)),
            dict(message),
        ],
        "historyPage": {"included": 3, "hasOlder": False, "olderMessagesCursor": None},
        "pendingDrafts": [],
        "context": {"effectiveTimezone": "Asia/Dhaka", "language": "en", "currentTime": "2026-10-17T06:10:00.100Z"},
    }
    body.update(overrides)
    return body


def _turn(action: str = "CHAT", reply: str = "Good morning. How can I help you today?", reply_type: str = "MESSAGE", **args) -> LLMTurn:
    return LLMTurn(content=None, tool_calls=[tool_call("submit_chat_turn", {"action": action, "reply": reply, "reply_type": reply_type, **args})])


def _meeting_draft(revision: int = 1, **payload) -> dict:
    return {
        "id": "chat-draft-meeting-001",
        "kind": "MEETING",
        "status": "NEEDS_CLARIFICATION",
        "revision": revision,
        "payload": {"title": "Meeting with Amit", "timezone": "Asia/Dhaka", **payload},
        "questions": [{"id": "meeting-start-time", "field": "startsAt", "question": "What exact time should the meeting start?",
                       "inputType": "datetime", "required": True}],
    }


def _task_draft() -> dict:
    return {"id": "chat-draft-task-001", "kind": "TASK", "status": "NEEDS_CLARIFICATION", "revision": 1, "payload": {"title": "Prepare the client proposal"}}


class SlowLLM:
    def __init__(self, turn: LLMTurn | None = None, delay: float = 0.3, error: Exception | None = None) -> None:
        self.turn, self.delay, self.error, self.calls = turn or _turn(), delay, error, 0

    async def complete(self, **_kwargs) -> LLMTurn:
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.turn


class Service:
    def __init__(self, tmp_path) -> None:
        self.store = ChatIdempotencyStore(tmp_path / "chat.sqlite3")
        self.llm: object | None = ScriptedLLM([_turn()])
        self.history_calls = 0
        self.older: list[dict] = []
        self.client = TestClient(app)

        async def loader(_request: dict) -> list[dict]:
            self.history_calls += 1
            return self.older

        app.dependency_overrides[get_chat_store] = lambda: self.store
        app.dependency_overrides[get_llm_client] = lambda: self.llm
        app.dependency_overrides[get_chat_history_loader] = lambda: loader
        # Lookup behaviour is covered in test_chat_lookups / test_ai_chat_transport.
        app.dependency_overrides[get_backend_context_client] = lambda: None

    def post(self, body: dict, headers: dict | None = None):
        return self.client.post(URL, headers=SECRET if headers is None else headers, json=body)


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    yield Service(tmp_path)
    app.dependency_overrides.clear()


def _ok(service: Service, body: dict) -> dict:
    response = service.post(body)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# Authentication and transport
# ---------------------------------------------------------------------------


def test_route_is_published_in_openapi(service):
    assert URL in service.client.get("/openapi.json").json()["paths"]


@pytest.mark.parametrize("headers", [{}, {"x-ai-actions-secret": "wrong"}])
def test_missing_or_wrong_secret_is_401(service, headers):
    response = service.post(_request(), headers=headers)
    assert response.status_code == 401
    assert response.json() == {"code": "UNAUTHORIZED", "message": "Missing or invalid x-ai-actions-secret header.", "retryable": False}


def test_success_is_raw_json_and_never_calls_out(service, monkeypatch):
    async def no_network(*_args, **_kwargs):
        raise AssertionError("the chat route must not call analyze-source or the Main Backend")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    body = _ok(service, _request("Good morning"))
    assert set(body) == {"schemaVersion", "turnId", "conversationId", "inReplyToMessageId", "reply", "result"}
    assert not {"success", "data", "analysis", "actions"} & set(body)


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


def test_response_echoes_ids_and_selected_agent_exactly(service):
    request = _request("Good morning")
    request["conversation"]["selectedAgent"]["imageUrl"] = "https://cdn.example.com/laura.png"
    body = _ok(service, request)
    assert body["turnId"] == request["turnId"]
    assert body["conversationId"] == CONVERSATION
    assert body["inReplyToMessageId"] == MESSAGE_ID
    assert body["reply"]["agent"] == request["conversation"]["selectedAgent"]
    assert body["reply"]["id"] == f"chat-reply-{MESSAGE_ID}-v1"
    assert body["reply"]["content"].strip()


def test_system_prompt_speaks_as_the_selected_agent(service):
    request = _request("Hi")
    request["conversation"]["selectedAgent"] = {"id": "agent-stitch", "name": "Stitch", "type": "SALES"}
    service.llm = ScriptedLLM([_turn()])
    body = _ok(service, request)
    assert body["reply"]["agent"] == {"id": "agent-stitch", "name": "Stitch", "type": "SALES"}
    assert service.llm.calls[0]["system"].startswith("You are Stitch, an AI Sales agent")


# ---------------------------------------------------------------------------
# Normal chat
# ---------------------------------------------------------------------------


def test_greeting_returns_message(service):
    body = _ok(service, _request("Good morning"))
    assert body["result"] == {"type": "MESSAGE"}
    assert body["reply"]["content"] == "Good morning. How can I help you today?"


def test_message_reply_never_claims_execution(service):
    service.llm = ScriptedLLM([_turn(reply="Done - I've scheduled the meeting with Amit for 3 PM.")])
    body = _ok(service, _request("Schedule it"))
    assert body["result"] == {"type": "MESSAGE"}
    assert "scheduled" not in body["reply"]["content"]


def test_context_rules_reach_the_model(service):
    service.llm = ScriptedLLM([_turn()])
    _ok(service, _request("Good morning"))
    system = service.llm.calls[0]["system"]
    assert "Saturday, 2026-10-17 12:10" in system and "Asia/Dhaka" in system  # 06:10Z in Dhaka (+06:00)
    assert "Never invent business facts" in system


# ---------------------------------------------------------------------------
# Clarification
# ---------------------------------------------------------------------------


def _vague_meeting_turn(**meeting) -> LLMTurn:
    return _turn(
        "MEETING",
        reply="What exact time should the meeting start, and what is Amit's email address?",
        reply_type="CLARIFICATION",
        asked_fields=["startsAt", "invitees"],
        draft_ref="NEW",
        meeting={"title": "Meeting with Amit", "start_local_date": "2026-10-18", "invitees_without_email": ["Amit"], **meeting},
    )


def test_missing_time_email_and_platform_become_questions_with_only_known_payload(service):
    service.llm = ScriptedLLM([_vague_meeting_turn()])
    body = _ok(service, _request())
    result = body["result"]
    assert result["type"] == "CLARIFICATION"
    assert result["draft"] == {"id": f"chat-draft-meeting-{MESSAGE_ID}", "kind": "MEETING",
                               "payload": {"title": "Meeting with Amit", "timezone": "Asia/Dhaka"}}
    questions = {q["field"]: q for q in result["questions"]}
    assert questions["startsAt"]["inputType"] == "datetime"
    assert questions["startsAt"]["question"] == "What time on October 18, 2026 should the meeting start?"
    assert questions["invitees"] == {"id": "invitee-email-amit", "field": "invitees", "question": "What email address should be used to invite Amit?",
                                     "inputType": "email", "required": True}
    assert questions["platform"]["inputType"] == "choice"
    assert [o["value"] for o in questions["platform"]["options"]] == ["ZOOM", "GOOGLE_MEET"]
    # The model's reply did not ask about the platform, so the deterministic one is used.
    assert "Zoom or Google Meet" in body["reply"]["content"]


def test_reply_from_model_is_kept_when_it_asks_for_every_missing_field(service):
    service.llm = ScriptedLLM([_vague_meeting_turn(platform="GOOGLE_MEET")])
    body = _ok(service, _request("Schedule a Google Meet with Amit tomorrow afternoon"))
    assert body["reply"]["content"] == "What exact time should the meeting start, and what is Amit's email address?"


def test_invented_email_is_never_used(service):
    service.llm = ScriptedLLM([_turn("MEETING", reply="Ready.", reply_type="PROPOSAL", draft_ref="NEW", meeting={
        "platform": "ZOOM", "title": "Meeting with Amit", "start_local_date": "2026-10-18", "start_local_time": "15:00",
        "invitee_emails": ["amit@company.com"],
    })])
    body = _ok(service, _request("Zoom with Amit tomorrow at 3 PM"))
    assert body["result"]["type"] == "CLARIFICATION"
    assert "invitees" not in body["result"]["draft"]["payload"]
    assert [q["field"] for q in body["result"]["questions"]] == ["invitees"]
    assert "amit@company.com" not in str(body)


def test_answer_completes_the_matching_draft_with_a_stable_id(service):
    request = _request("Use amit@example.com and schedule it tomorrow at 3 PM on Google Meet", pendingDrafts=[_meeting_draft()])
    service.llm = ScriptedLLM([_turn("MEETING", reply="The meeting proposal is ready for your review.", reply_type="PROPOSAL",
                                     draft_ref="chat-draft-meeting-001", meeting={
        "platform": "GOOGLE_MEET", "title": "Meeting with Amit", "start_local_date": "2026-10-18", "start_local_time": "15:00",
        "invitee_emails": ["amit@example.com"],
    })])
    body = _ok(service, request)
    assert body["result"] == {
        "type": "MEETING_PROPOSAL",
        "draftId": "chat-draft-meeting-001",
        "proposal": {"platform": "GOOGLE_MEET", "title": "Meeting with Amit", "startsAt": "2026-10-18T09:00:00.000Z",
                     "timezone": "Asia/Dhaka", "invitees": ["amit@example.com"]},
    }
    assert body["reply"]["content"] == "The meeting proposal is ready for your review."


def test_draft_id_stays_stable_while_still_incomplete(service):
    request = _request("Use amit@example.com", pendingDrafts=[_meeting_draft()])
    service.llm = ScriptedLLM([_turn("MEETING", reply="What time?", reply_type="CLARIFICATION", asked_fields=["startsAt", "platform"],
                                     draft_ref="chat-draft-meeting-001", meeting={"invitee_emails": ["amit@example.com"]})])
    result = _ok(service, request)["result"]
    assert result["type"] == "CLARIFICATION"
    assert result["draft"]["id"] == "chat-draft-meeting-001"
    assert result["draft"]["payload"] == {"title": "Meeting with Amit", "timezone": "Asia/Dhaka", "invitees": ["amit@example.com"]}


def test_unknown_draft_reference_continues_the_only_open_draft(service):
    request = _request("Use amit@example.com", pendingDrafts=[_meeting_draft()])
    service.llm = ScriptedLLM([_turn("MEETING", reply="What time?", reply_type="CLARIFICATION", draft_ref="made-up-id",
                                     meeting={"invitee_emails": ["amit@example.com"]})])
    assert _ok(service, request)["result"]["draft"]["id"] == "chat-draft-meeting-001"


def test_ambiguous_answer_with_multiple_drafts_asks_which(service):
    request = _request("Make it tomorrow", pendingDrafts=[_meeting_draft(), _task_draft()])
    service.llm = ScriptedLLM([_turn("ASK_WHICH_DRAFT", reply="", reply_type="CLARIFICATION")])
    # An empty reply is malformed; the retry also asks.
    service.llm.script.append(_turn("ASK_WHICH_DRAFT", reply="Do you mean the meeting with Amit or the client proposal task?", reply_type="CLARIFICATION"))
    body = _ok(service, request)
    assert body["result"] == {"type": "MESSAGE"}  # no draft is changed while it is unclear which one is meant
    assert body["reply"]["content"] == "Do you mean the meeting with Amit or the client proposal task?"


def test_older_draft_revision_never_overrides_a_newer_one(service):
    newer = _meeting_draft(revision=3, platform="ZOOM")
    older = _meeting_draft(revision=2, platform="GOOGLE_MEET", agenda="Old agenda")
    request = _request("Use amit@example.com", pendingDrafts=[newer, older])
    service.llm = ScriptedLLM([_turn("MEETING", reply="What time?", reply_type="CLARIFICATION", draft_ref="chat-draft-meeting-001",
                                     meeting={"invitee_emails": ["amit@example.com"]})])
    payload = _ok(service, request)["result"]["draft"]["payload"]
    assert payload["platform"] == "ZOOM" and "agenda" not in payload


# ---------------------------------------------------------------------------
# Task
# ---------------------------------------------------------------------------


def test_complete_task_request_returns_a_proposal_without_guessed_ids(service):
    service.llm = ScriptedLLM([_turn("TASK", reply="I've created the task for you.", reply_type="PROPOSAL", draft_ref="NEW", task={
        "title": "Prepare the client proposal", "description": "Prepare and review it before the client call.",
        "department": "STRATEGY", "priority": "HIGH", "due_local_date": "2026-10-19", "due_local_time": "17:00",
        "estimated_duration_minutes": 90, "tags": ["client", "proposal"],
        "assignedToUserId": "6ab750494438958c8b717d20", "stakeholderIds": ["6ab750494438958c8b717d21"],
    })])
    body = _ok(service, _request("Create a high priority task to prepare the client proposal by Monday 5 PM"))
    assert body["result"] == {
        "type": "TASK_PROPOSAL",
        "draftId": f"chat-draft-task-{MESSAGE_ID}",
        "proposal": {"title": "Prepare the client proposal", "description": "Prepare and review it before the client call.",
                     "department": "STRATEGY", "priority": "HIGH", "dueDate": "2026-10-19T11:00:00.000Z",
                     "estimatedDurationMinutes": 90, "tags": ["client", "proposal"]},
    }
    assert body["reply"]["content"] == "The task proposal is ready for your review."


def test_task_without_a_title_asks_for_one(service):
    service.llm = ScriptedLLM([_turn("TASK", reply="What should the task be?", reply_type="CLARIFICATION", asked_fields=["title"], draft_ref="NEW")])
    result = _ok(service, _request("Create a task"))["result"]
    assert result["type"] == "CLARIFICATION"
    assert result["draft"]["payload"] == {}
    assert [q["field"] for q in result["questions"]] == ["title"]


def test_task_due_date_without_time_is_asked_not_guessed(service):
    service.llm = ScriptedLLM([_turn("TASK", reply="Ready.", reply_type="PROPOSAL", task={"title": "Send invoice", "due_local_date": "2026-10-19"})])
    result = _ok(service, _request("Task: send invoice by Monday"))["result"]
    assert result["type"] == "CLARIFICATION"
    assert result["draft"]["payload"] == {"title": "Send invoice"}
    assert result["questions"][0]["question"] == "What time on October 19, 2026 is the task due?"


def test_pending_task_draft_keeps_backend_supplied_assignee(service):
    draft = _task_draft()
    draft["payload"]["assignedToUserId"] = "6ab750494438958c8b717d20"
    service.llm = ScriptedLLM([_turn("TASK", reply="Ready for review.", reply_type="PROPOSAL", draft_ref="chat-draft-task-001", task={"priority": "LOW"})])
    result = _ok(service, _request("Make it low priority", pendingDrafts=[draft]))["result"]
    assert result["proposal"] == {"title": "Prepare the client proposal", "assignedToUserId": "6ab750494438958c8b717d20", "priority": "LOW"}


# ---------------------------------------------------------------------------
# Meeting
# ---------------------------------------------------------------------------


def test_complete_meeting_request_validates_every_field(service):
    service.llm = ScriptedLLM([_turn("MEETING", reply="Your meeting has been scheduled!", reply_type="PROPOSAL", draft_ref="NEW", meeting={
        "platform": "ZOOM", "title": "Project plan", "agenda": "Discuss next steps", "start_local_date": "2026-10-18",
        "start_local_time": "15:00", "duration_minutes": 30, "invitee_emails": ["Amit@Example.com"], "send_bot": True,
    })])
    body = _ok(service, _request("Zoom with amit@example.com tomorrow 3pm for 30 min about the project plan, send the notetaker"))
    proposal = body["result"]["proposal"]
    assert body["result"]["type"] == "MEETING_PROPOSAL"
    assert proposal == {"platform": "ZOOM", "title": "Project plan", "agenda": "Discuss next steps", "startsAt": "2026-10-18T09:00:00.000Z",
                        "durationMinutes": 30, "timezone": "Asia/Dhaka", "invitees": ["amit@example.com"], "sendBot": True}
    assert body["reply"]["content"] == "The meeting proposal is ready for your review."


def test_explicit_timezone_is_converted_deterministically(service):
    service.llm = ScriptedLLM([_turn("MEETING", reply="Ready for review.", reply_type="PROPOSAL", meeting={
        "platform": "ZOOM", "title": "Sync", "start_local_date": "2026-10-20", "start_local_time": "09:00", "timezone": "America/New_York",
    })])
    proposal = _ok(service, _request("Zoom sync Tuesday 9am New York time"))["result"]["proposal"]
    assert proposal["startsAt"] == "2026-10-20T13:00:00.000Z" and proposal["timezone"] == "America/New_York"


def test_meeting_in_the_past_is_asked_again(service):
    service.llm = ScriptedLLM([_turn("MEETING", reply="Ready.", reply_type="PROPOSAL", meeting={
        "platform": "ZOOM", "title": "Sync", "start_local_date": "2026-10-17", "start_local_time": "09:00",
    })])
    result = _ok(service, _request("Zoom sync today at 9am"))["result"]
    assert result["type"] == "CLARIFICATION"
    assert result["questions"][0]["question"].startswith("That time has already passed")


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------


def test_history_is_sent_to_the_model_in_order(service):
    service.llm = ScriptedLLM([_turn()])
    _ok(service, _request("Good morning"))
    messages = service.llm.calls[0]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert [m["content"] for m in messages] == ["I need to speak with Amit", "I can help schedule that meeting.", "Good morning"]
    assert service.llm.calls[0]["force_tool"] == "submit_chat_turn"


def test_older_history_is_not_fetched_unless_available_and_requested(service):
    _ok(service, _request("Good morning"))
    assert service.history_calls == 0
    request = _request("Good morning", historyPage={"included": 3, "hasOlder": True, "olderMessagesCursor": "older-1", "olderMessagesPath": HISTORY_PATH})
    service.llm = ScriptedLLM([_turn()])
    request["idempotencyKey"] = "another-key"
    _ok(service, request)
    assert service.history_calls == 0
    assert [t["function"]["name"] for t in service.llm.calls[0]["tools"]] == ["submit_chat_turn", "load_older_messages"]


def test_requested_older_page_is_fetched_once_and_prepended(service):
    service.older = [_message("old-1", "USER", "Amit's email is amit@example.com", "2026-10-10T06:00:00.000Z")]
    request = _request("Schedule it", historyPage={"included": 3, "hasOlder": True, "olderMessagesCursor": "older-1", "olderMessagesPath": HISTORY_PATH})
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("load_older_messages", {})]),
        _turn("MEETING", reply="Ready for review.", reply_type="PROPOSAL", meeting={
            "platform": "ZOOM", "title": "Meeting with Amit", "start_local_date": "2026-10-18", "start_local_time": "15:00",
            "invitee_emails": ["amit@example.com"],
        }),
    ])
    body = _ok(service, request)
    assert service.history_calls == 1
    second = service.llm.calls[1]
    assert second["messages"][0]["content"] == "Amit's email is amit@example.com"
    assert [t["function"]["name"] for t in second["tools"]] == ["submit_chat_turn"]
    assert body["result"]["proposal"]["invitees"] == ["amit@example.com"]  # grounded by the older page


async def test_history_loader_follows_only_this_conversations_internal_route(monkeypatch):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    monkeypatch.setattr(settings, "backend_api_url", "https://main.example.com")
    seen: list[httpx.Request] = []

    async def fake_send(self, request, **_kwargs):
        seen.append(request)
        return httpx.Response(200, request=request, json={
            "conversation": {"id": CONVERSATION, "organizationId": ORG, "status": "ACTIVE"},
            "items": [
                _message("m2", "AI", "second", "2026-10-10T06:00:02.000Z"),
                _message("m1", "USER", "first", "2026-10-10T06:00:00.000Z"),
                {"id": "bad", "senderType": "ROBOT", "content": "x", "createdAt": "2026-10-10T06:00:01.000Z"},
            ],
            "pagination": {"limit": 50, "hasMore": False, "nextCursor": None},
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    request = _request(historyPage={"included": 3, "hasOlder": True, "olderMessagesCursor": "older-1", "olderMessagesPath": HISTORY_PATH})
    items = await fetch_older_messages(request)
    assert [m["id"] for m in items] == ["m1", "m2"]  # chronological, invalid entries dropped
    assert seen[0].url.path == f"/api/v1/ai-internal/organizations/{ORG}/conversations/{CONVERSATION}/messages"
    assert seen[0].url.params["cursor"] == "older-1" and seen[0].headers["x-ai-actions-secret"] == "gateway-secret"

    for path in (
        f"/api/v1/ai-internal/organizations/other-org/conversations/{CONVERSATION}/messages",
        f"/api/v1/conversations/{CONVERSATION}/messages",
        f"https://evil.example.com/api/v1/ai-internal/organizations/{ORG}/conversations/{CONVERSATION}/messages",
    ):
        seen.clear()
        assert await fetch_older_messages(_request(historyPage={"included": 3, "hasOlder": True, "olderMessagesCursor": None, "olderMessagesPath": path})) == []
        assert seen == []


async def test_history_from_another_conversation_is_discarded(monkeypatch):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")

    async def fake_send(self, request, **_kwargs):
        return httpx.Response(200, request=request, json={"conversation": {"id": "other", "organizationId": ORG},
                                                          "items": [_message("m1", "USER", "x", "2026-10-10T06:00:00.000Z")]})

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    request = _request(historyPage={"included": 3, "hasOlder": True, "olderMessagesCursor": None, "olderMessagesPath": HISTORY_PATH})
    assert await fetch_older_messages(request) == []


# ---------------------------------------------------------------------------
# Idempotency and concurrency
# ---------------------------------------------------------------------------


def test_identical_retry_returns_the_same_response_without_regenerating(service):
    service.llm = ScriptedLLM([_vague_meeting_turn()])  # a second model call would raise
    first = service.post(_request())
    retry = _request()
    retry["context"]["currentTime"] = "2026-10-17T06:10:03.000Z"  # rebuilt seconds later
    second = service.post(retry)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


@pytest.mark.parametrize("mutate", [
    lambda b: b["message"].update(content="Something else"),
    lambda b: b["conversation"]["selectedAgent"].update(id="another-agent"),
    lambda b: b["recentMessages"].reverse(),
    lambda b: b["pendingDrafts"].append(_task_draft()),
    lambda b: b["context"].update(effectiveTimezone="Europe/London"),
    lambda b: b["conversation"].update(id="another-conversation"),
])
def test_same_key_with_changed_input_is_409(service, mutate):
    assert service.post(_request("Good morning")).status_code == 200
    changed = _request("Good morning")
    mutate(changed)
    response = service.post(changed)
    assert response.status_code == 409
    assert response.json() == {"code": "IDEMPOTENCY_CONFLICT", "message": "idempotencyKey was already used with a different chat turn.", "retryable": False}


async def test_concurrent_duplicates_do_not_diverge(service):
    service.llm = SlowLLM(delay=0.3)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(*(client.post(URL, headers=SECRET, json=_request("Good morning")) for _ in range(3)))
    assert [r.status_code for r in responses] == [200, 200, 200]
    assert responses[0].json() == responses[1].json() == responses[2].json()
    assert service.llm.calls == 1


def test_store_survives_a_new_instance(service, tmp_path):
    first = _ok(service, _request("Good morning"))
    service.store = ChatIdempotencyStore(tmp_path / "chat.sqlite3")
    service.llm = None  # a regeneration would fail with 503
    assert _ok(service, _request("Good morning")) == first


# ---------------------------------------------------------------------------
# Error contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(schemaVersion="2.0"),
    lambda b: b["message"].update(content="   "),
    lambda b: b["message"].update(senderType="AI"),
    lambda b: b["context"].update(effectiveTimezone="Mars/Olympus"),
    lambda b: b["context"].update(currentTime="tomorrow"),
    lambda b: b["recentMessages"].append(copy.deepcopy(b["message"])),  # current message twice
    lambda b: b.pop("historyPage"),
])
def test_invalid_request_is_400_without_echoing_private_text(service, mutate):
    body = _request("My private secret plan")
    mutate(body)
    response = service.post(body)
    assert response.status_code == 400
    error = response.json()
    assert error["code"] == "INVALID_CHAT_REQUEST" and error["retryable"] is False
    assert "private secret plan" not in response.text


@pytest.mark.parametrize("error, status, code", [
    (LLMRateLimitError("OpenAI rate limit: secret details"), 429, "RATE_LIMITED"),
    (RuntimeError("OpenAI request failed: upstream 502"), 503, "MODEL_UNAVAILABLE"),
])
def test_model_failures_are_bounded_retryable_errors(service, error, status, code):
    service.llm = SlowLLM(delay=0, error=error)
    response = service.post(_request("Good morning"))
    assert response.status_code == status
    assert response.json()["code"] == code and response.json()["retryable"] is True
    assert "secret details" not in response.text and "upstream" not in response.text
    service.llm = ScriptedLLM([_turn()])  # the failed attempt released its claim
    assert service.post(_request("Good morning")).status_code == 200


def test_model_timeout_is_408(service, monkeypatch):
    monkeypatch.setattr(settings, "chat_llm_timeout_seconds", 0.05)
    service.llm = SlowLLM(delay=1)
    response = service.post(_request("Good morning"))
    assert response.status_code == 408 and response.json()["retryable"] is True


def test_unconfigured_model_is_503(service):
    service.llm = None
    assert service.post(_request("Good morning")).status_code == 503


def test_repeatedly_malformed_model_output_is_422_never_a_fallback_200(service):
    service.llm = ScriptedLLM([LLMTurn(content="plain text, no tool call"), _turn(action="DANCE"), _turn(reply="")])
    response = service.post(_request("Good morning"))
    assert response.status_code == 422
    assert response.json() == {"code": "CHAT_RESULT_UNAVAILABLE", "message": "A valid chat result could not be produced for this turn.", "retryable": False}


def test_a_meeting_with_known_attendees_is_titled_instead_of_asking(service):
    service.llm = ScriptedLLM([_turn("MEETING", "When, and what is Amit's email?", "CLARIFICATION",
                                     meeting={"platform": "GOOGLE_MEET", "invitees_without_email": ["Amit"]})])

    result = _ok(service, _request("Schedule a Google Meet with Amit"))["result"]

    assert result["type"] == "CLARIFICATION"
    assert result["draft"]["payload"]["title"] == "Meeting with Amit"
    assert "title" not in [q["field"] for q in result["questions"]]


def test_a_meeting_with_no_known_attendee_still_asks_for_a_title(service):
    service.llm = ScriptedLLM([_turn("MEETING", "What is it about?", "CLARIFICATION", meeting={"platform": "ZOOM"})])

    result = _ok(service, _request("Set up a Zoom meeting"))["result"]

    assert "title" in [q["field"] for q in result["questions"]]


# ---------------------------------------------------------------------------
# A date or time given in one turn is kept on the next
# ---------------------------------------------------------------------------


def _pending(result: dict, revision: int = 1) -> dict:
    """The pending draft Main Backend stores from a CLARIFICATION result and sends back."""
    draft = result["draft"]
    return {"id": draft["id"], "kind": draft["kind"], "status": "NEEDS_CLARIFICATION", "revision": revision,
            "payload": draft["payload"], "questions": result["questions"]}


def _next(content: str, drafts: list[dict], key: str) -> dict:
    return _request(content, pendingDrafts=drafts, idempotencyKey=key, turnId=key)


def test_a_meeting_date_survives_a_turn_that_does_not_repeat_it(service):
    # The screenshot: "...meeting with monir hossaing in november 16", then "i want to say monir hossain".
    service.llm = ScriptedLLM([
        _turn("MEETING", "When?", "CLARIFICATION", meeting={"invitees_without_email": ["Monir Hossaing"], "start_local_date": "2026-11-16"}),
        _turn("MEETING", "Which time?", "CLARIFICATION", draft_ref="chat-draft-meeting-" + MESSAGE_ID, meeting={"invitees_without_email": ["Monir Hossain"]}),
    ])
    first = _ok(service, _request("could you please schedule a meeting with monir hossaing in november 16"))["result"]
    assert [q["question"] for q in first["questions"] if q["field"] == "startsAt"] == ["What time on November 16, 2026 should the meeting start?"]

    second = _ok(service, _next("i want to say monir hossain", [_pending(first)], "turn-2"))["result"]

    assert second["draft"]["id"] == first["draft"]["id"]
    assert [q["question"] for q in second["questions"] if q["field"] == "startsAt"] == ["What time on November 16, 2026 should the meeting start?"]
    assert '"startsAtSoFar": {"localDate": "2026-11-16"}' in service.llm.calls[1]["system"]  # the model is told too


def test_a_time_given_later_completes_the_remembered_date(service):
    service.llm = ScriptedLLM([
        _turn("MEETING", "When?", "CLARIFICATION", meeting={"platform": "ZOOM", "invitee_emails": ["amit@example.com"], "start_local_date": "2026-11-16"}),
        _turn("MEETING", "Ready.", "PROPOSAL", draft_ref="chat-draft-meeting-" + MESSAGE_ID, meeting={"start_local_time": "15:00"}),
    ])
    first = _ok(service, _request("Zoom meeting with amit@example.com on November 16"))["result"]

    second = _ok(service, _next("at 3 pm", [_pending(first)], "turn-2"))["result"]

    assert second["type"] == "MEETING_PROPOSAL"
    assert second["proposal"]["startsAt"] == "2026-11-16T09:00:00.000Z"  # 3 PM in Asia/Dhaka


def test_a_time_given_first_waits_for_its_date(service):
    service.llm = ScriptedLLM([
        _turn("MEETING", "Which day?", "CLARIFICATION", meeting={"platform": "ZOOM", "invitee_emails": ["amit@example.com"], "start_local_time": "15:00"}),
        _turn("MEETING", "Ready.", "PROPOSAL", draft_ref="chat-draft-meeting-" + MESSAGE_ID, meeting={"start_local_date": "2026-11-20"}),
    ])
    first = _ok(service, _request("Zoom meeting with amit@example.com at 3 pm"))["result"]
    assert [q["question"] for q in first["questions"] if q["field"] == "startsAt"] == ["Which date should the meeting start at 3:00 PM?"]

    second = _ok(service, _next("on Friday the 20th", [_pending(first)], "turn-2"))["result"]

    assert second["proposal"]["startsAt"] == "2026-11-20T09:00:00.000Z"


def test_moving_a_meeting_to_another_day_keeps_its_time(service):
    draft = _meeting_draft(platform="ZOOM", startsAt="2026-11-16T09:00:00.000Z", invitees=["amit@example.com"])
    draft["questions"] = []
    service.llm = ScriptedLLM([_turn("MEETING", "Ready.", "PROPOSAL", draft_ref=draft["id"], meeting={"start_local_date": "2026-11-20"})])

    result = _ok(service, _request("move it to Friday", pendingDrafts=[draft]))["result"]

    assert result["proposal"]["startsAt"] == "2026-11-20T09:00:00.000Z"


def test_a_task_due_date_is_not_dropped_when_the_next_turn_omits_it(service):
    service.llm = ScriptedLLM([
        _turn("TASK", "What time?", "CLARIFICATION", task={"title": "Prepare proposal for Monir", "due_local_date": "2026-11-20"}),
        _turn("TASK", "Which time?", "CLARIFICATION", draft_ref="chat-draft-task-" + MESSAGE_ID, task={"title": "Prepare proposal for Monir Hossain"}),
        _turn("TASK", "Ready.", "PROPOSAL", draft_ref="chat-draft-task-" + MESSAGE_ID, task={"due_local_time": "15:00"}),
    ])
    first = _ok(service, _request("He wants a proposal by Friday"))["result"]
    second = _ok(service, _next("I mean Monir Hossain", [_pending(first)], "turn-2"))["result"]

    assert second["type"] == "CLARIFICATION"
    assert [q["question"] for q in second["questions"]] == ["What time on November 20, 2026 is the task due?"]

    third = _ok(service, _next("at 3 pm", [_pending(second, revision=2)], "turn-3"))["result"]
    assert third["type"] == "TASK_PROPOSAL" and third["proposal"]["dueDate"] == "2026-11-20T09:00:00.000Z"


def test_the_calendar_lists_five_weeks_with_day_offsets():
    from datetime import date

    from src.chat_turn import _calendar

    lines = _calendar(date(2026, 11, 14)).splitlines()  # a Saturday
    assert lines[0] == "- this week: Sat 2026-11-14 (+0, today), Sun 2026-11-15 (+1, tomorrow)"
    assert lines[1].startswith("- next week: Mon 2026-11-16 (+2)")
    assert "Sat 2026-11-28 (+14)" in lines[2] and "Wed 2026-11-25 (+11)" in lines[2]
    assert lines[-1].endswith("Fri 2026-12-18 (+34)")
