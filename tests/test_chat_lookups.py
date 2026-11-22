"""CRM and calendar grounding for POST /api/v1/ai/chat.

Covers the Customer and Calendar Context API acceptance list as it applies to
chat: requester/org ids come from Main Backend, a CRM match is always confirmed
(even a single one), ambiguous matches are listed, free slots come only from
Main Backend's suggestions, clashes are warned about, and any lookup failure
falls back to asking.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

import httpx
import pytest

from app.deps import get_backend_context_client
from app.main import app
from src.backend_context import BackendContextClient, BackendContextError, parse_events, parse_suggestions
from src.chat_lookups import LookupScope, LookupSession
from src.config import settings
from src.llm import LLMTurn

from .fakes import ScriptedLLM, tool_call
from .test_ai_chat import ORG, Service, _meeting_draft, _ok, _request, _turn

REQUESTER = {"userId": "6b0000000000000000000001", "name": "Business Owner"}
AMIT = {"id": "c1", "name": "Amit Rahman", "email": "amit@acme.com", "company": "Acme Ltd.", "jobTitle": "CTO"}
AMIT_2 = {"id": "c2", "name": "Amit Das", "email": "amit.das@globex.com", "company": "Globex"}
AMIT_3 = {"id": "c3", "name": "Amit Sen", "company": "Initech"}
CRM_QUESTION = (
    "I found Amit Rahman (CTO, Acme Ltd., amit@acme.com) in your CRM. Is this the Amit you want to invite?"
)


class FakeContext:
    configured = True

    def __init__(self, customers=None, suggestions=None, events=None, fail=False, availability="AVAILABLE") -> None:
        self.customers = customers or {}
        self.suggestions = suggestions or []
        self.events = events or []
        self.fail = fail
        self.availability = availability
        self.calls: list[tuple] = []

    def _check(self) -> None:
        if self.fail:
            raise BackendContextError(503, "down")

    async def search_customers(self, org, requester, search, **kwargs):
        self.calls.append(("search", org, requester, search))
        self._check()
        items = self.customers.get(search.lower(), [])
        return {"items": items, "pagination": {"page": 1, "limit": 10, "total": len(items), "pages": 1}}

    async def get_customer(self, org, requester, customer_id, **kwargs):
        self.calls.append(("customer", org, requester, customer_id))
        self._check()
        return {"customer": {"contactId": customer_id, "profile": {"name": "Amit Rahman"}, "tasks": {"items": []}}}

    async def list_calendar_events(self, org, requester, start, end, **kwargs):
        self.calls.append(("events", org, requester, start, end))
        self._check()
        return {"items": self.events, "pagination": {"total": len(self.events)}}

    async def get_availability(self, org, requester, start, end, timezone, **kwargs):
        self.calls.append(("availability", org, requester, start, end, timezone, kwargs))
        self._check()
        return {
            "dataAvailability": {"availability": "AVAILABLE"},
            "availability": {"availability": self.availability, "suggestions": self.suggestions},
        }


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    svc = Service(tmp_path)
    svc.context = FakeContext()
    app.dependency_overrides[get_backend_context_client] = lambda: svc.context
    yield svc
    app.dependency_overrides.clear()


def _meeting_turn(reply="Which details?", **meeting) -> LLMTurn:
    return _turn("MEETING", reply, "CLARIFICATION", asked_fields=["invitees", "startsAt"], meeting={"title": "Meeting with Amit", **meeting})


def _with_requester(content="Schedule a Zoom meeting with Amit tomorrow at 15:00", **overrides) -> dict:
    return _request(content, requester=dict(REQUESTER), **overrides)


# ---------------------------------------------------------------------------
# Customer resolution
# ---------------------------------------------------------------------------


def test_single_crm_match_still_asks_for_confirmation(service):
    service.context.customers = {"amit": [AMIT]}
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", invitees_without_email=["Amit"])])

    body = _ok(service, _with_requester())

    assert ("search", ORG, REQUESTER["userId"], "Amit") in service.context.calls
    result = body["result"]
    assert result["type"] == "CLARIFICATION"
    assert "invitees" not in result["draft"]["payload"]  # not used before the organizer confirms
    [question] = [q for q in result["questions"] if q["field"] == "invitees"]
    assert question == {
        "id": "invitee-crm-amit",
        "field": "invitees",
        "question": CRM_QUESTION,
        "inputType": "choice",
        "required": True,
        "options": [{"label": "Yes, invite Amit Rahman", "value": "amit@acme.com"}, {"label": "No, someone else", "value": "NONE"}],
    }
    assert body["reply"]["content"] == CRM_QUESTION  # the model never saw the match, so its reply is replaced


def test_several_crm_matches_are_listed_for_the_organizer_to_choose(service):
    service.context.customers = {"amit": [AMIT, AMIT_2, AMIT_3]}
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", invitees_without_email=["Amit"])])

    [question] = [q for q in _ok(service, _with_requester())["result"]["questions"] if q["field"] == "invitees"]

    assert question["inputType"] == "choice"
    assert "1) Amit Rahman (CTO, Acme Ltd., amit@acme.com)" in question["question"]
    assert "2) Amit Das (Globex, amit.das@globex.com)" in question["question"]
    assert "3) Amit Sen (Initech) - no email on file" in question["question"]
    assert [o["value"] for o in question["options"]] == ["amit@acme.com", "amit.das@globex.com", "NONE"]


def test_no_crm_match_asks_for_the_email(service):
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", invitees_without_email=["Amit"])])

    [question] = [q for q in _ok(service, _with_requester())["result"]["questions"] if q["field"] == "invitees"]

    assert question["id"] == "invitee-email-amit"
    assert question["inputType"] == "email"
    assert question["question"].startswith("I couldn't find Amit in your CRM.")


def _draft_offering_amit() -> dict:
    draft = _meeting_draft(platform="ZOOM", startsAt="2026-10-18T09:00:00.000Z")
    draft["questions"] = [{"id": "invitee-crm-amit", "field": "invitees", "question": CRM_QUESTION, "inputType": "choice", "required": True}]
    return draft


def test_confirmed_crm_match_becomes_the_invitee(service):
    service.llm = ScriptedLLM([_turn("MEETING", "The meeting proposal is ready for your review.", "PROPOSAL",
                                     draft_ref="chat-draft-meeting-001", meeting={"invitee_emails": ["amit@acme.com"]})])

    body = _ok(service, _with_requester("Yes, that's him", pendingDrafts=[_draft_offering_amit()]))

    assert body["result"]["type"] == "MEETING_PROPOSAL"
    assert body["result"]["proposal"]["invitees"] == ["amit@acme.com"]
    assert "ready for your review" in body["reply"]["content"]


def test_crm_email_never_offered_to_the_organizer_is_dropped(service):
    # The model copied an address from a lookup without asking: not grounded.
    service.llm = ScriptedLLM([_turn("MEETING", "Ready.", "PROPOSAL", meeting={
        "title": "Meeting with Amit", "platform": "ZOOM", "start_local_date": "2026-10-18", "start_local_time": "15:00",
        "invitee_emails": ["amit@acme.com"]})])

    result = _ok(service, _with_requester())["result"]

    assert result["type"] == "CLARIFICATION"
    assert "invitees" not in result["draft"]["payload"]


def test_none_of_these_skips_the_crm_and_asks_for_the_email(service):
    service.context.customers = {"amit": [AMIT]}
    service.llm = ScriptedLLM([_meeting_turn(draft_ref="chat-draft-meeting-001", invitees_not_in_crm=["Amit"])])

    result = _ok(service, _with_requester("No, a different Amit", pendingDrafts=[_draft_offering_amit()]))["result"]

    assert not [c for c in service.context.calls if c[0] == "search"]
    assert [q["id"] for q in result["questions"]] == ["invitee-email-amit"]


def test_model_cannot_skip_the_crm_on_its_own(service):
    # No CRM-match question was ever asked, so "not in CRM" from the model is ignored.
    service.context.customers = {"amit": [AMIT]}
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", invitees_not_in_crm=["Amit"])])

    result = _ok(service, _with_requester())["result"]

    assert ("search", ORG, REQUESTER["userId"], "Amit") in service.context.calls
    assert [q["id"] for q in result["questions"]] == ["invitee-crm-amit"]


@pytest.mark.parametrize("requester", [None, {"name": "No id"}, {"userId": "", "name": "Empty id"}, {"userId": "u1"}])
def test_a_turn_without_a_requester_id_is_rejected_before_any_work(service, requester):
    body = _request("Schedule a Zoom meeting with Amit tomorrow at 15:00")
    if requester is None:
        body.pop("requester")
    else:
        body["requester"] = requester

    response = service.post(body)

    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_CHAT_REQUEST"
    assert "requester" in response.json()["message"]
    assert service.context.calls == [] and service.llm.calls == []


def test_an_empty_requester_name_is_accepted(service):
    service.llm = ScriptedLLM([_turn()])
    assert _ok(service, _request("Good morning", requester={"userId": REQUESTER["userId"], "name": ""}))["result"] == {"type": "MESSAGE"}


def test_lookups_use_only_the_requester_from_the_request(service):
    service.context.customers = {"amit": [AMIT]}
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", invitees_without_email=["Amit"])])

    _ok(service, _with_requester())

    assert service.context.calls
    assert {call[1:3] for call in service.context.calls} == {(ORG, REQUESTER["userId"])}


def test_lookup_failure_falls_back_to_asking(service):
    service.context.fail = True
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", invitees_without_email=["Amit"])])

    result = _ok(service, _with_requester())["result"]

    assert [q["question"] for q in result["questions"]] == [
        "What time on October 18, 2026 should the meeting start?",
        "What email address should be used to invite Amit?",
    ]


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------


def test_date_without_time_offers_only_suggested_free_slots(service):
    service.context.suggestions = [
        {"startsAt": "2026-10-18T04:00:00.000Z", "endsAt": "2026-10-18T04:30:00.000Z"},
        {"startsAt": "2026-10-18T09:00:00.000Z", "endsAt": "2026-10-18T09:30:00.000Z"},
    ]
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", invitee_emails=[])])

    result = _ok(service, _with_requester("Schedule a Zoom meeting tomorrow"))["result"]

    [call] = [c for c in service.context.calls if c[0] == "availability"]
    assert call[3] == datetime.fromisoformat("2026-10-18T00:00:00+06:00")  # local day in the organizer's timezone
    assert call[5] == "Asia/Dhaka"
    [question] = result["questions"]
    assert question["id"] == "meeting-start-time--on-2026-10-18"  # the date is remembered with the draft
    assert question["inputType"] == "choice"
    assert question["question"] == "On October 18, 2026 you're free at 10:00 AM and 3:00 PM (Asia/Dhaka). Which time should the meeting start?"
    assert question["options"] == [
        {"label": "10:00 AM–10:30 AM", "value": "2026-10-18 10:00"},
        {"label": "3:00 PM–3:30 PM", "value": "2026-10-18 15:00"},
    ]


def test_unavailable_calendar_is_not_treated_as_free(service):
    service.context.availability = "UNAVAILABLE"
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18")])

    [question] = _ok(service, _with_requester("Schedule a Zoom meeting tomorrow"))["result"]["questions"]

    assert question["inputType"] == "datetime"
    assert question["question"] == "What time on October 18, 2026 should the meeting start?"


def test_clashing_time_is_held_back_with_free_alternatives(service):
    service.context.events = [{"title": "Board review", "startTime": "2026-10-18T08:30:00.000Z", "endTime": "2026-10-18T09:30:00.000Z"}]
    service.context.suggestions = [{"startsAt": "2026-10-18T04:00:00.000Z", "endsAt": "2026-10-18T04:30:00.000Z"}]
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", invitee_emails=[])])

    result = _ok(service, _with_requester("Schedule a Zoom meeting tomorrow at 3pm"))["result"]

    assert result["type"] == "CLARIFICATION"
    assert "startsAt" not in result["draft"]["payload"]
    [question] = result["questions"]
    assert question["id"] == "meeting-start-conflict--on-2026-10-18"
    assert question["question"].startswith('You already have "Board review" from 2:30 PM–3:30 PM on October 18, 2026, which overlaps 3:00 PM.')
    assert "You're free that day at 10:00 AM." in question["question"]
    assert question["options"][-1] == {"label": "Keep 3:00 PM anyway", "value": "keep 2026-10-18 15:00"}


def test_organizer_can_keep_a_clashing_time_after_the_warning(service):
    service.context.events = [{"title": "Board review", "startTime": "2026-10-18T08:30:00.000Z", "endTime": "2026-10-18T09:30:00.000Z"}]
    draft = _meeting_draft(platform="ZOOM")
    draft["questions"] = [{"id": "meeting-start-conflict", "field": "startsAt", "question": "You already have ...", "inputType": "choice"}]
    service.llm = ScriptedLLM([_turn("MEETING", "The meeting proposal is ready for your review.", "PROPOSAL", draft_ref="chat-draft-meeting-001",
                                     meeting={"start_local_date": "2026-10-18", "start_local_time": "15:00", "keep_conflicting_time": True})])

    result = _ok(service, _with_requester("Keep 3pm anyway", pendingDrafts=[draft]))["result"]

    assert result["type"] == "MEETING_PROPOSAL"
    assert result["proposal"]["startsAt"] == "2026-10-18T09:00:00.000Z"


def test_keep_flag_without_a_prior_warning_is_ignored(service):
    service.context.events = [{"title": "Board review", "startTime": "2026-10-18T08:30:00.000Z", "endTime": "2026-10-18T09:30:00.000Z"}]
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", keep_conflicting_time=True)])

    result = _ok(service, _with_requester("Schedule a Zoom meeting tomorrow at 3pm"))["result"]

    assert [q["id"] for q in result["questions"]] == ["meeting-start-conflict--on-2026-10-18"]


def test_free_time_produces_a_proposal(service):
    service.llm = ScriptedLLM([_turn("MEETING", "The meeting proposal is ready for your review.", "PROPOSAL", meeting={
        "title": "Sync", "platform": "ZOOM", "start_local_date": "2026-10-18", "start_local_time": "15:00"})])

    result = _ok(service, _with_requester("Schedule a Zoom sync tomorrow at 3pm"))["result"]

    assert result["type"] == "MEETING_PROPOSAL"
    assert sorted(c[0] for c in service.context.calls) == ["availability", "events"]


# ---------------------------------------------------------------------------
# Model lookups
# ---------------------------------------------------------------------------


def test_model_can_search_the_crm_and_sees_the_results(service):
    service.context.customers = {"acme": [AMIT]}
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("search_customers", {"query": "Acme"})]),
        _turn("CHAT", "I found Amit Rahman (CTO at Acme Ltd.). Is that who you mean?"),
    ])

    body = _ok(service, _with_requester("What's going on with Acme?"))

    assert body["result"] == {"type": "MESSAGE"}
    first, second = service.llm.calls
    assert first["force_tool"] is None
    assert "search_customers" in str(first["tools"])
    assert "CRM and calendar lookups" in first["system"]
    tool_message = second["messages"][-1]
    assert tool_message["role"] == "tool" and "amit@acme.com" in tool_message["content"]
    assert "One match: use it now" in tool_message["content"]


def test_customer_context_only_loads_ids_a_search_returned(service):
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("get_customer_context", {"customer_id": "made-up"})]),
        _turn("CHAT", "I couldn't load that customer."),
    ])

    _ok(service, _with_requester("Tell me about customer made-up"))

    assert not [c for c in service.context.calls if c[0] == "customer"]
    assert "Only a customer id returned by search_customers" in service.llm.calls[1]["messages"][-1]["content"]


def test_lookup_rounds_are_bounded(service, monkeypatch):
    monkeypatch.setattr(settings, "chat_max_lookup_rounds", 2)
    search = LLMTurn(content=None, tool_calls=[tool_call("search_customers", {"query": "x"})])
    service.llm = ScriptedLLM([search, search, _turn()])

    _ok(service, _with_requester("Hi"))

    assert service.llm.calls[2]["force_tool"] == "submit_chat_turn"
    assert len(service.llm.calls[2]["tools"]) == 1


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


def test_client_sends_secret_requester_and_bounded_params():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"items": [], "pagination": {"total": 0}})

    client = BackendContextClient(base_url="https://main.test", secret="s3cret", transport=httpx.MockTransport(handler))
    asyncio.run(client.search_customers("org/1", "user-1", "Acme", limit=500))
    start, end = datetime.fromisoformat("2026-10-18T00:00:00+06:00"), datetime.fromisoformat("2026-10-19T00:00:00+06:00")
    asyncio.run(client.get_availability("org1", "user-1", start, end, "Asia/Dhaka", duration_minutes=5))

    search, availability = seen
    assert search.headers["x-ai-actions-secret"] == "s3cret"
    assert search.url.raw_path.split(b"?")[0] == b"/api/v1/ai-internal/organizations/org%2F1/customers"
    assert search.url.params["requesterUserId"] == "user-1"
    assert search.url.params["limit"] == "100"
    assert availability.url.params["from"] == "2026-10-17T18:00:00.000Z"
    assert availability.url.params["suggestionDurationMinutes"] == "15"
    assert availability.url.params["timezone"] == "Asia/Dhaka"


def test_client_errors_carry_only_the_status():
    client = BackendContextClient(base_url="https://main.test", secret="s", transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"message": "nope"})))

    with pytest.raises(BackendContextError) as error:
        asyncio.run(client.search_customers("org", "user", "Acme"))

    assert error.value.status == 401


def test_parsers_ignore_what_they_cannot_read():
    assert parse_suggestions({"availability": {"availability": "UNAVAILABLE", "suggestions": []}}) is None
    assert parse_suggestions({"availability": {"availability": "AVAILABLE", "suggestions": [{"start": "bad"}, {"start": "2026-10-18T04:00:00Z"}]}})[0][0].hour == 4
    events = parse_events({"items": [
        {"title": "A", "startTime": "2026-10-18T04:00:00Z", "endTime": "2026-10-18T05:00:00Z"},
        {"title": "B", "startTime": "2026-10-18T04:00:00Z", "endTime": "2026-10-18T05:00:00Z", "status": "CANCELLED"},
        {"title": "C", "start": {"dateTime": "2026-10-18T06:00:00Z"}, "end": {"dateTime": "2026-10-18T07:00:00Z"}},
    ]})
    assert [e.title for e in events] == ["A", "C"]


# ---------------------------------------------------------------------------
# Customers mentioned in any request
# ---------------------------------------------------------------------------

JOHN = {"id": "c9", "name": "John Carter", "email": "john@carter.io", "company": "Carter & Co"}
JOHN_TEXT = "I found John Carter (Carter & Co, john@carter.io) in your CRM. Is this the John you mean?"
CLIENT_EXAMPLE = "Laura, I spoke with John. He wants a proposal by Friday. Follow up with him tomorrow."


def _proposal_task(**extra) -> LLMTurn:
    return _turn("TASK", "The task proposal is ready for your review.", "PROPOSAL", task={
        "title": "Prepare proposal for John", "due_local_date": "2026-10-23", "due_local_time": "17:00"}, **extra)


def test_task_mentioning_a_customer_asks_to_confirm_the_crm_match(service):
    service.context.customers = {"john": [JOHN]}
    service.llm = ScriptedLLM([_proposal_task(customer_mentions=["John", "Laura"], other_requests=["follow-up meeting with John tomorrow"])])

    body = _ok(service, _with_requester(CLIENT_EXAMPLE))

    assert [c[3] for c in service.context.calls if c[0] == "search"] == ["John"]  # never the agent herself
    result = body["result"]
    assert result["type"] == "CLARIFICATION"
    assert result["draft"]["payload"]["title"] == "Prepare proposal for John"
    [question] = result["questions"]
    assert question == {
        "id": "customer-crm-john", "field": "customer", "question": JOHN_TEXT, "inputType": "choice", "required": True,
        "options": [{"label": "Yes, John Carter", "value": "john@carter.io"}, {"label": "No, someone else", "value": "NONE"}],
    }
    assert body["reply"]["content"] == f"{JOHN_TEXT}\n\nNext, I'll prepare: follow-up meeting with John tomorrow."


def test_confirmed_customer_is_attached_to_the_task(service):
    service.context.customers = {"john@carter.io": [JOHN], "john": [JOHN]}
    draft = {"id": "chat-draft-task-001", "kind": "TASK", "status": "NEEDS_CLARIFICATION", "revision": 1,
             "payload": {"title": "Prepare proposal for John"},
             "questions": [{"id": "customer-crm-john", "field": "customer", "question": JOHN_TEXT, "inputType": "choice"}]}
    service.llm = ScriptedLLM([_proposal_task(draft_ref="chat-draft-task-001", customer_mentions=["John"], confirmed_customers=["john@carter.io"])])

    body = _ok(service, _with_requester("Yes", pendingDrafts=[draft]))

    assert body["result"]["type"] == "TASK_PROPOSAL"
    assert body["result"]["proposal"]["description"] == "Customer: John Carter (Carter & Co, john@carter.io)"
    assert body["reply"]["content"] == "The task proposal is ready for your review."


def test_confirmation_of_a_record_never_shown_is_not_trusted(service):
    service.context.customers = {"john@carter.io": [JOHN], "john": [JOHN]}
    service.llm = ScriptedLLM([_proposal_task(customer_mentions=["John"], confirmed_customers=["john@carter.io"])])

    result = _ok(service, _with_requester(CLIENT_EXAMPLE))["result"]

    assert result["type"] == "CLARIFICATION"
    assert [q["id"] for q in result["questions"]] == ["customer-crm-john"]
    assert "description" not in result["draft"]["payload"]


def test_customer_not_in_crm_is_said_plainly_and_the_task_still_prepared(service):
    service.llm = ScriptedLLM([_proposal_task(customer_mentions=["John"])])

    body = _ok(service, _with_requester(CLIENT_EXAMPLE))

    assert body["result"]["type"] == "TASK_PROPOSAL"
    assert body["reply"]["content"] == (
        "The task proposal is ready for your review.\n\nI couldn't find John in your CRM, so this isn't linked to a customer record."
    )


def test_none_of_these_stops_asking_about_that_customer(service):
    service.context.customers = {"john": [JOHN]}
    service.llm = ScriptedLLM([_proposal_task(customer_mentions=["John"], customers_not_in_crm=["John"])])
    history = [
        {"id": "m1", "senderType": "USER", "content": CLIENT_EXAMPLE, "createdAt": "2026-10-17T06:08:00.000Z"},
        {"id": "m2", "senderType": "AI", "content": JOHN_TEXT, "createdAt": "2026-10-17T06:08:02.000Z"},
    ]

    result = _ok(service, _with_requester("No, a different John", recentMessages=history))["result"]

    assert result["type"] == "TASK_PROPOSAL"


def test_question_about_a_customer_confirms_before_answering(service):
    service.context.customers = {"john": [JOHN, {**JOHN, "id": "c10", "email": "john@other.com", "company": "Other"}]}
    service.llm = ScriptedLLM([_turn("CHAT", "John is a key account with an open proposal.", customer_mentions=["John"])])

    body = _ok(service, _with_requester("How is John doing?"))

    assert body["result"] == {"type": "MESSAGE"}
    assert body["reply"]["content"].startswith('I found 2 matches for "John" in your CRM: 1) John Carter (Carter & Co, john@carter.io); 2) John Carter (Other, john@other.com).')


def test_without_lookups_the_model_is_told_it_cannot_see_the_crm(service):
    app.dependency_overrides[get_backend_context_client] = lambda: None  # Main Backend not configured
    service.llm = ScriptedLLM([_turn()])

    _ok(service, _request("Is John in the CRM?"))

    assert "You cannot see the CRM or the calendar" in service.llm.calls[0]["system"]
    assert "customer_mentions" not in str(service.llm.calls[0]["tools"])


def test_customer_confirmed_for_a_task_is_not_asked_again_as_meeting_invitee(service):
    service.context.customers = {"john@carter.io": [JOHN], "john": [JOHN]}
    history = [
        {"id": "m1", "senderType": "USER", "content": CLIENT_EXAMPLE, "createdAt": "2026-10-17T06:08:00.000Z"},
        {"id": "m2", "senderType": "AI", "content": JOHN_TEXT, "createdAt": "2026-10-17T06:08:02.000Z"},
    ]
    service.llm = ScriptedLLM([_turn("MEETING", "The meeting proposal is ready for your review.", "PROPOSAL", confirmed_customers=["john@carter.io"],
                                     meeting={"title": "Follow-up with John", "platform": "ZOOM", "start_local_date": "2026-10-18",
                                              "start_local_time": "11:00", "invitees_without_email": ["John"]})])

    result = _ok(service, _with_requester("Now prepare the follow-up for tomorrow 11am on Zoom", recentMessages=history))["result"]

    assert result["type"] == "MEETING_PROPOSAL"
    assert result["proposal"]["invitees"] == ["john@carter.io"]


def test_a_customer_missing_from_the_crm_is_reported_once(service):
    earlier = [
        {"id": "6b00000000000000000000a1", "senderType": "USER", "content": CLIENT_EXAMPLE, "createdAt": "2026-10-17T06:00:00.000Z"},
        {"id": "6b00000000000000000000a2", "senderType": "AI", "createdAt": "2026-10-17T06:00:05.000Z",
         "content": "What time is it due?\n\nI couldn’t find John in your CRM, so this isn't linked to a customer record."},
    ]
    service.llm = ScriptedLLM([_proposal_task(customer_mentions=["John"])])
    body = _with_requester("at 3 pm")
    body["recentMessages"] = [*earlier, *body["recentMessages"]]

    reply = _ok(service, body)["reply"]["content"]

    assert "John" not in reply  # said once already (even with a typographic apostrophe)


def test_a_confirmed_customer_is_written_once_whatever_the_capitalisation():
    from types import SimpleNamespace

    from src.chat_turn import _attach_customers

    kongkon = SimpleNamespace(email="kongkon@gmail.com", describe=lambda: "kongkon (kongkon@gmail.com)")
    payload = {"title": "Prepare proposal for Kongkon", "description": "Prepare a proposal.\n\nCustomer: Kongkon (kongkon@gmail.com)"}

    assert _attach_customers("TASK", payload, [kongkon]) == payload
    fresh = _attach_customers("TASK", {"title": "Prepare proposal"}, [kongkon])
    assert fresh["description"] == "Customer: kongkon (kongkon@gmail.com)"


# ---------------------------------------------------------------------------
# Typos, listing customers, and side questions while a draft is pending
# ---------------------------------------------------------------------------

KONGKON_ROW = {"id": "6af40fef9ff07abe4d79f244", "name": "kongkon", "email": "kongkon@gmail.com"}
MONIR_ROW = {"id": "6af40b4a9ff07abe4d79ed95", "name": "Monir Hossain", "email": "monir.bdcalling@gmail.com", "company": "Bd Calling It"}


@pytest.mark.parametrize(("typed", "expected"), [
    ("kokon", ["kongkon"]), ("konkon", ["kongkon"]), ("Monir", ["Monir Hossain"]), ("monr", ["Monir Hossain"]),
    ("Tauhid", []), ("ab", []),
])
def test_close_matches_offer_likely_misspellings(typed, expected):
    from src.backend_context import parse_customers
    from src.chat_lookups import close_matches

    candidates, _ = parse_customers({"items": [KONGKON_ROW, MONIR_ROW, {"id": "x3", "name": "saurov", "email": "saurov@gmail.com"}]})
    assert [c.name for c in close_matches(typed, candidates)] == expected


def test_a_misspelled_invitee_gets_a_did_you_mean_question(service):
    service.context.customers = {"": [KONGKON_ROW, MONIR_ROW]}  # the empty search lists customers
    service.llm = ScriptedLLM([_meeting_turn(platform="ZOOM", start_local_date="2026-10-18", start_local_time="15:00", invitees_without_email=["Kokon"])])

    result = _ok(service, _with_requester("Schedule a Zoom meeting with kokon tomorrow at 3pm"))["result"]

    [question] = result["questions"]
    assert question["question"] == "I couldn't find Kokon in your CRM. Did you mean kongkon (kongkon@gmail.com)? If not, what email address should be used to invite them?"
    assert [o["value"] for o in question["options"]] == ["kongkon@gmail.com", "NONE"]
    assert question["id"] == "invitee-crm-kokon"  # answering "yes" follows the normal CRM confirmation


def test_an_empty_customer_search_lists_customers():
    context = FakeContext(customers={"": [KONGKON_ROW, MONIR_ROW]})
    session = LookupSession(LookupScope.from_request(_with_requester("show me all my CRM customers"), context))

    result = json.loads(asyncio.run(session.execute("search_customers", {"query": ""})))

    assert [c["name"] for c in result["customers"]] == ["kongkon", "Monir Hossain"]
    assert context.calls[-1][3] == ""


def test_a_side_question_is_answered_not_replaced_by_an_earlier_customer_question(service):
    service.context.customers = {"monir": [MONIR_ROW]}
    service.llm = ScriptedLLM([_turn("CHAT", "There are no events on your calendar this week.", customer_mentions=["Monir"])])

    body = _ok(service, _with_requester("can you check all of our schedule??"))

    assert body["reply"]["content"] == "There are no events on your calendar this week."


def test_a_single_crm_match_is_used_and_named_not_asked_about(service):
    """One exact match: the answer stands and says which record it used (several
    matches still ask first - see test_question_about_a_customer_confirms_before_answering)."""
    service.context.customers = {"monir": [MONIR_ROW]}
    service.llm = ScriptedLLM([_turn("CHAT", "Monir's deal is in negotiation.", customer_mentions=["Monir"])])

    body = _ok(service, _with_requester("how is the deal with Monir going?"))

    assert body["reply"]["content"] == (
        "Monir's deal is in negotiation.\n\n"
        "I used Monir Hossain (Bd Calling It, monir.bdcalling@gmail.com) from your CRM for Monir; tell me if you meant someone else."
    )
