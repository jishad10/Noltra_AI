"""Several pieces of work in one chat turn, task planning, and the call, follow-up
and CRM-record lookups behind "create tasks from my last call" and "which deals
are at risk".
"""

from __future__ import annotations

from src.llm import LLMTurn

from .fakes import ScriptedLLM, tool_call
from .test_ai_chat import ORG, URL, _ok, _turn
from .test_chat_business import REQUESTER, _asks, _authorized, service  # noqa: F401 - fixture

# ---------------------------------------------------------------------------
# Several pieces of work in one turn
# ---------------------------------------------------------------------------


def test_one_message_can_produce_several_drafts(service):
    service.llm = ScriptedLLM([_turn(
        "TASK", "Here's what I prepared.", "PROPOSAL", draft_ref="NEW",
        task={"title": "Follow up with John", "due_local_date": "2026-10-18", "due_local_time": "10:00"},
        more_work=[
            {"action": "MEETING", "meeting": {"title": "Meeting with John", "platform": "ZOOM", "invitees_without_email": ["John"]}},
            {"action": "TASK", "task": {"title": "Update John's CRM record", "department": "SALES"}},
        ],
    )])

    body = _ok(service, _asks("Follow up with John tomorrow at 10am, update his CRM and schedule a Zoom meeting with him next week"))

    results = body["results"]
    assert [r["type"] for r in results] == ["TASK_PROPOSAL", "CLARIFICATION", "TASK_PROPOSAL"]
    assert body["result"] == results[0]
    message_id = _asks()["message"]["id"]
    assert results[0]["draftId"] == f"chat-draft-task-{message_id}"
    assert results[1]["draft"]["id"] == f"chat-draft-meeting-{message_id}-2"
    assert results[2]["draftId"] == f"chat-draft-task-{message_id}-3"
    # The invitee of the second piece of work was searched in the CRM like any other.
    assert ("search", ORG, REQUESTER["userId"], "John") in service.context.calls
    reply = body["reply"]["content"]
    assert reply.startswith("Here's what I prepared.")
    assert "Also prepared:" in reply
    assert 'For the meeting "Meeting with John": What exact date and time should the meeting start?' in reply
    assert 'The task "Update John\'s CRM record" is ready for your review.' in reply


def test_a_workflow_summary_keeps_its_text_and_takes_the_first_draft_as_result(service):
    summary = "**Acme is close.** Pricing is agreed; the signed order form and a security review are missing."
    service.llm = ScriptedLLM([_turn(
        "CHAT", summary,
        more_work=[
            {"action": "TASK", "task": {"title": "Send Acme the order form", "due_local_date": "2026-10-20", "due_local_time": "09:00"}},
            {"action": "TASK", "task": {"title": "Book the security review with Acme IT"}},
        ],
    )])

    body = _ok(service, _asks("Get Acme ready for closing"))

    assert body["result"]["type"] == "TASK_PROPOSAL" and body["result"]["proposal"]["title"] == "Send Acme the order form"
    assert [r["type"] for r in body["results"]] == ["TASK_PROPOSAL", "TASK_PROPOSAL"]
    assert body["results"][0]["draftId"].endswith("-2") and body["results"][1]["draftId"].endswith("-3")
    assert body["reply"]["content"].startswith(summary)
    assert body["reply"]["content"].count("ready for your review") == 2
    assert "done whole, in one turn" in service.llm.calls[0]["system"]


def test_a_single_piece_of_work_has_no_results_list(service):
    body = _ok(service, _asks("Good morning"))
    assert "results" not in body
    service.llm = ScriptedLLM([_turn("TASK", "Ready.", "PROPOSAL", draft_ref="NEW", task={"title": "Call Acme"}, more_work=[])])
    request = _asks("add a task to call Acme")
    request["turnId"] = request["idempotencyKey"] = "chat-turn-second"
    body = _ok(service, request)
    assert "results" not in body and body["result"]["type"] == "TASK_PROPOSAL"


def test_more_work_is_bounded_and_ignores_unknown_actions(service):
    service.llm = ScriptedLLM([_turn(
        "TASK", "Ready.", "PROPOSAL", draft_ref="NEW", task={"title": "First"},
        more_work=[{"action": "EMAIL", "task": {"title": "ignored"}}, *({"action": "TASK", "task": {"title": f"Task {i}"}} for i in range(9))],
    )])

    body = _ok(service, _asks("lots of tasks"))

    assert len(body["results"]) == 6  # the first plus at most five more


def test_multi_draft_turns_replay_identically(service):
    service.llm = ScriptedLLM([_turn("TASK", "Ready.", "PROPOSAL", draft_ref="NEW", task={"title": "A"}, more_work=[{"action": "TASK", "task": {"title": "B"}}])])
    first = _ok(service, _asks("A and B"))
    assert _ok(service, _asks("A and B")) == first and len(first["results"]) == 2


def test_task_planning_fields_reach_the_proposal(service):
    service.llm = ScriptedLLM([_turn(
        "TASK", "I suggest Friday because the review needs two days.", "PROPOSAL", draft_ref="NEW",
        task={"title": "Launch the winter campaign", "due_local_date": "2026-10-23", "due_local_time": "17:00", "priority": "HIGH",
              "subtasks": ["Brief the designer", "Approve the creatives", "Schedule the posts"],
              "dependencies": ["Winter pricing sign-off"], "required_attachments": ["Brand guidelines"], "reminder_minutes_before_due": 120},
    )])

    proposal = _ok(service, _asks("plan the winter campaign launch"))["result"]["proposal"]

    assert [s["title"] for s in proposal["subtasks"]] == ["Brief the designer", "Approve the creatives", "Schedule the posts"]
    assert proposal["dependencies"] == [{"title": "Winter pricing sign-off"}]
    assert proposal["requiredAttachments"] == [{"name": "Brand guidelines"}]
    assert proposal["reminder"] == {"enabled": True, "minutesBeforeDue": 120}
    assert "3 to 7 subtasks as a checklist" in service.llm.calls[0]["system"]


# ---------------------------------------------------------------------------
# Calls, meetings, follow-ups and CRM records
# ---------------------------------------------------------------------------


def test_last_call_lookups_use_the_call_intelligence_routes(service):
    source_id = "6b00000000000000000000c1"
    service.context.routes = {
        "/api/v1/call-intelligence": {"items": [
            {"source": {"type": "CALL_TRANSCRIPT", "id": source_id}, "kind": "CALL", "title": "Call with Rahim", "occurredAt": "2026-10-16T09:00:00.000Z",
             "durationSeconds": 420, "contact": {"id": "c9", "name": "Rahim", "email": "rahim@acme.test"},
             "aiActions": {"proposalId": "p1", "pending": 1, "executed": 0}, "detailsPath": "/x"},
        ], "pagination": {"total": 1}, "summary": {"totalSources": 1}},
        f"/api/v1/call-intelligence/{source_id}/details": {
            "source": {"type": "CALL_TRANSCRIPT", "id": source_id},
            "metadata": {"title": "Call with Rahim", "occurredAt": "2026-10-16T09:00:00.000Z", "callSid": "CA1", "organizationId": ORG},
            "audio": {"url": "secret"}, "transcript": {"text": "..."},
            "analysis": {"summary": "- Rahim will pay by Friday.\n- Send the price list.",
                         "sentimentAnalysis": {"score": {"positive": 60, "neutral": 30, "negative": 10}},
                         "customerIntelligence": {"healthScore": 80, "riskLevel": "LOW"},
                         "classifiedSegments": [{"category": "COMMITMENT", "speaker": "Rahim", "text": "We'll pay by Friday", "id": "s1"}]},
            "actions": [{"actionId": "a1", "actionType": "CREATE_TASK", "status": "PENDING", "payload": {"title": "Send updated price list"}}],
        },
    }
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("list_recent_calls_and_meetings", {"kind": "CALL", "limit": 500})]),
        LLMTurn(content=None, tool_calls=[tool_call("get_call_or_meeting_details", {"source_type": "CALL_TRANSCRIPT", "source_id": source_id})]),
        _turn("TASK", "Two tasks from your call with Rahim.", "PROPOSAL", draft_ref="NEW", task={"title": "Confirm Rahim's payment on Friday"}),
    ])

    body = service.client.post(URL, headers=_authorized(), json=_asks("create tasks from my last call")).json()

    assert body["result"]["type"] == "TASK_PROPOSAL"
    paths = [(path, params) for path, _, params in service.context.user_calls]
    assert paths[0] == ("/api/v1/call-intelligence", {"limit": 50, "kind": "CALL"})
    assert paths[1] == (f"/api/v1/call-intelligence/{source_id}/details", {"sourceType": "CALL_TRANSCRIPT", "taskLimit": 20, "meetingLimit": 20})
    listed = service.llm.calls[1]["messages"][-1]["content"]
    assert '"daysAgo": 1' in listed and '"name": "Rahim"' in listed and "proposalId" not in listed
    details = service.llm.calls[2]["messages"][-1]["content"]
    assert "Rahim will pay by Friday" in details and "We'll pay by Friday" in details
    assert '"title": "Send updated price list"' in details and "secret" not in details and "callSid" not in details


def test_follow_ups_and_stale_records_lookups(service):
    service.context.routes = {
        "/api/v1/calendar/follow-ups": {"items": [
            {"id": "f1", "source": {"type": "GOOGLE_MEET", "id": "6b00000000000000000000d1"}, "status": "PENDING", "detectionScore": 82, "detectedAt": "2026-10-10T09:00:00.000Z"},
        ], "pagination": {"total": 1}},
        "/api/v1/crm/records": {"items": [
            {"id": "r1", "provider": "HUBSPOT", "objectType": "deals", "externalId": "d-77", "archived": False, "providerUpdatedAt": "2026-08-01T00:00:00.000Z",
             "properties": {"dealname": "Acme renewal", "amount": "12000", "dealstage": "contractsent", "closedate": "2026-09-30", "description": "long text"}},
        ], "pagination": {"total": 1}},
    }
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[
            tool_call("list_pending_follow_ups", {"limit": 5}),
            tool_call("list_crm_records", {"object_type": "deals", "not_updated_for_days": 30, "provider": "hubspot", "limit": 10}),
        ]),
        _turn("CHAT", "One deal looks at risk: Acme renewal, $12,000, not updated for 77 days."),
    ])

    body = service.client.post(URL, headers=_authorized(), json=_asks("which deals are at risk?")).json()

    assert body["result"] == {"type": "MESSAGE"}
    by_path = {path: params for path, _, params in service.context.user_calls}
    assert by_path["/api/v1/calendar/follow-ups"] == {"status": "PENDING", "limit": 5}
    # 30 days before context.currentTime (2026-10-17T06:10:00.100Z)
    assert by_path["/api/v1/crm/records"] == {"objectType": "deals", "provider": "HUBSPOT", "limit": 10, "updatedTo": "2026-09-17T06:10:00.100Z"}
    answers = "\n".join(m["content"] for m in service.llm.calls[1]["messages"] if m["role"] == "tool")
    assert '"daysOpen": 7' in answers and '"daysSinceUpdate": 77' in answers
    assert '"dealname": "Acme renewal"' in answers and "long text" not in answers
    assert "list_crm_records" in str(service.llm.calls[0]["tools"]) and "Which deals are at risk" in service.llm.calls[0]["system"]


def test_two_names_for_the_same_crm_record_ask_once(service):
    john = {"id": "6af40fef9ff07abe4d79f111", "name": "John Carter", "email": "john@acme.test", "company": "Acme Ltd."}
    service.context.customers = {"john": [john], "acme": [john]}
    service.llm = ScriptedLLM([_turn("TASK", "Prepared.", "PROPOSAL", draft_ref="NEW", task={"title": "Send Acme the quote"}, customer_mentions=["John", "Acme"])])

    body = _ok(service, _asks("Send John at Acme the quote"))

    questions = [q["question"] for q in body["result"]["questions"]]
    assert questions == ["I found John Carter (Acme Ltd., john@acme.test) in your CRM. Is this the John you mean?"]


def test_a_workflow_keeps_its_summary_above_the_details(service):
    john = {"id": "6af40fef9ff07abe4d79f111", "name": "John Carter", "email": "john@acme.test", "company": "Acme Ltd."}
    service.context.customers = {"acme": [john]}
    summary = "**Acme is one signature away.** The quote is agreed; legal still needs the security questionnaire."
    service.llm = ScriptedLLM([_turn(
        "TASK", summary, "PROPOSAL", draft_ref="NEW", customer_mentions=["Acme"],
        task={"title": "Send Acme the security questionnaire"},
        more_work=[{"action": "TASK", "task": {"title": "Chase the signed order form", "due_local_date": "2026-10-21", "due_local_time": "10:00"}}],
    )])

    body = _ok(service, _asks("Get Acme ready for closing"))

    reply = body["reply"]["content"]
    assert reply.startswith(summary)
    assert "I found John Carter (Acme Ltd., john@acme.test) in your CRM. Is this the Acme you mean?" in reply
    # The second task is about the same customer, so it shares the one confirmation instead of repeating it.
    assert reply.endswith('Also prepared:\n- The task "Chase the signed order form" is prepared and waits for the same answer.')
    assert [r["type"] for r in body["results"]] == ["CLARIFICATION", "CLARIFICATION"]
    assert body["results"][1]["questions"][0]["question"] == body["results"][0]["questions"][0]["question"]


def test_a_crm_draft_without_a_record_is_named_plainly(service):
    service.llm = ScriptedLLM([_turn(
        "TASK", "Prepared.", "PROPOSAL", draft_ref="NEW", task={"title": "Follow up with John"},
        more_work=[{"action": "CRM_RECORD_UPDATE", "crm_update": {"properties": {"lead status": "connected"}}}],
    )])

    body = _ok(service, _asks("follow up with John and set his lead status to connected"))

    assert "For the CRM update: Which CRM should be updated?" in body["reply"]["content"]
    assert "None" not in body["reply"]["content"]


def test_meeting_preparation_is_a_briefing_not_a_meeting(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Tomorrow at 11:00 you meet John Carter about pricing. Three things to raise: ...")])

    body = _ok(service, _asks("Prepare me for tomorrow's meeting"))

    assert body["result"] == {"type": "MESSAGE"}
    assert "is not a meeting to schedule: it is a briefing" in service.llm.calls[0]["system"]


def test_confirm_first_replies_are_sent_back_to_do_the_work(service):
    john = {"id": "6af40fef9ff07abe4d79f111", "name": "John Carter", "email": "john@acme.test", "company": "Acme Ltd."}
    service.context.customers = {"acme": [john]}
    service.llm = ScriptedLLM([
        _turn("CHAT", "I found one CRM match: John Carter at Acme Ltd. Please confirm this is the Acme you mean, and I'll gather the context.", customer_mentions=["Acme"]),
        LLMTurn(content=None, tool_calls=[tool_call("search_customers", {"query": "Acme"})]),
        _turn("CHAT", "**Acme is close.** Pricing agreed; legal needs the questionnaire. I used John Carter at Acme Ltd.", customer_mentions=["Acme"],
              more_work=[{"action": "TASK", "task": {"title": "Send Acme the security questionnaire"}}]),
    ])

    body = _ok(service, _asks("Get Acme ready for closing"))

    nudge = service.llm.calls[1]["messages"][-1]
    assert nudge["role"] == "tool" and "with exactly one CRM match you use it now" in nudge["content"]
    assert body["result"]["type"] == "CLARIFICATION" and body["result"]["draft"]["payload"]["title"] == "Send Acme the security questionnaire"
    assert body["reply"]["content"].startswith("**Acme is close.**")


def test_promising_to_prepare_is_nudged_too(service):
    service.llm = ScriptedLLM([
        _turn("CHAT", "I'm pulling together the latest context now and will share the brief shortly."),
        LLMTurn(content=None, tool_calls=[tool_call("list_calendar_events", {"from_date": "2026-10-18", "to_date": "2026-10-18"})]),
        _turn("CHAT", "Tomorrow you have no meetings on the calendar."),
    ])

    body = _ok(service, _asks("Prepare me for tomorrow's meeting"))

    assert "only promises to look something up or prepare something" in service.llm.calls[1]["messages"][-1]["content"]
    assert body["reply"]["content"] == "Tomorrow you have no meetings on the calendar."


def test_a_task_that_merely_restates_a_multi_step_request_is_sent_back(service):
    service.llm = ScriptedLLM([
        _turn("TASK", "Ready for review.", "PROPOSAL", draft_ref="NEW", task={"title": "Get Acme ready for closing"}),
        LLMTurn(content=None, tool_calls=[tool_call("search_customers", {"query": "Acme"})]),
        _turn("CHAT", "**Acme status.** Two items are open.", more_work=[
            {"action": "TASK", "task": {"title": "Send Acme the security questionnaire"}},
            {"action": "TASK", "task": {"title": "Send the revised 12-month quote", "due_local_date": "2026-10-21", "due_local_time": "09:00"}},
        ]),
    ])

    body = _ok(service, _asks("Get Acme ready for closing"))

    assert "a task titled like the request itself is not the work" in service.llm.calls[1]["messages"][-1]["content"]
    assert [r["type"] for r in body["results"]] == ["TASK_PROPOSAL", "TASK_PROPOSAL"]
    assert body["reply"]["content"].startswith("**Acme status.**")


def test_a_short_request_that_is_a_task_is_not_sent_back(service):
    service.llm = ScriptedLLM([_turn("TASK", "Ready for review.", "PROPOSAL", draft_ref="NEW", task={"title": "Call Acme"})])

    body = _ok(service, _asks("call Acme"))

    assert body["result"]["type"] == "TASK_PROPOSAL" and len(service.llm.calls) == 1


def test_a_crm_update_among_several_pieces_of_work_is_validated_too(service, monkeypatch):
    from .test_ai_chat_transport import CrmContext

    service.context = CrmContext()
    service.context.customers = {"acme": []}
    from app.deps import get_backend_context_client
    from app.main import app
    app.dependency_overrides[get_backend_context_client] = lambda: service.context
    service.llm = ScriptedLLM([_turn(
        "TASK", "Both are ready.", "PROPOSAL", draft_ref="NEW", task={"title": "Call Acme about the renewal"},
        more_work=[{"action": "CRM_RECORD_UPDATE", "crm_update": {"provider": "HUBSPOT", "object_type": "deals", "external_id": "d-77", "properties": {"dealstage": "Closed Won"}}}],
    )])

    body = _ok(service, _asks("call Acme about the renewal and mark the deal closed won"))

    assert [r["type"] for r in body["results"]] == ["TASK_PROPOSAL", "CRM_RECORD_UPDATE_PROPOSAL"]
    crm = body["results"][1]["proposal"]
    assert crm["properties"] == {"dealstage": "closedwon"}  # the option label became its real value
    assert crm["expectedProviderUpdatedAt"] == "2026-11-12T08:00:00.000Z"
    assert ("crm_schema", "HUBSPOT", "deals", REQUESTER["userId"]) in service.context.calls
    assert 'The CRM update "deals d-77" is ready for your review.' in body["reply"]["content"]


def test_a_piece_of_work_that_cannot_be_prepared_is_said_not_dropped(service):
    """The plain FakeContext has no CRM routes, so the CRM piece cannot be checked."""
    service.llm = ScriptedLLM([_turn(
        "TASK", "Prepared.", "PROPOSAL", draft_ref="NEW", task={"title": "Call Acme"},
        more_work=[{"action": "CRM_RECORD_UPDATE", "crm_update": {"provider": "HUBSPOT", "object_type": "deals", "external_id": "d-77", "properties": {"amount": 5}}}],
    )])

    body = _ok(service, _asks("call Acme and set the deal amount to 5"))

    assert "results" not in body and body["result"]["type"] == "TASK_PROPOSAL"
    assert "CRM update not prepared: I can't reach your HubSpot data right now" in body["reply"]["content"]
