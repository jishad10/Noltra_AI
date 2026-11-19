"""Business data in POST /api/v1/ai/chat: the organizer's dashboards.

"How is my business doing?", "give me an ROI report" and similar questions are
answered from Main Backend's existing organizer routes (ROI dashboard, organizer
dashboard, task overview, top priorities, AI workforce, CRM revenue), read on
behalf of the organizer with the access token Main Backend forwards on the
streamed transport. Covers: the token is used only when it verifiably belongs to
the turn's requester, the lookups are offered only then, responses are compacted
without turning UNAVAILABLE into zero, permission errors are explained rather
than guessed around, and the token never changes the turn's idempotency.
"""

from __future__ import annotations

import time

import jwt
import pytest

from app.deps import get_backend_context_client
from app.main import app
from src.backend_context import BackendContextError
from src.chat_business import compact_overview, compact_roi, compact_workforce, requester_token, weekly_trend
from src.config import settings
from src.llm import LLMTurn

from .conftest import TEST_JWT_SECRET, make_token
from .fakes import ScriptedLLM, tool_call
from .test_ai_chat import ORG, SECRET, URL, Service, _ok, _request, _turn
from .test_chat_lookups import REQUESTER, FakeContext

ROI_PATH = "/api/v1/roi-dashboard"


def _organizer_token(**overrides) -> str:
    claims = {"user_id": REQUESTER["userId"], "organization_id": ORG, "tokenType": "access", "role": "OWNER"}
    claims.update(overrides)
    return make_token(**claims)


def _authorized(token: str | None = None) -> dict[str, str]:
    return {**SECRET, "Authorization": f"Bearer {token or _organizer_token()}"}


def _card(current: int, previous: int, **extra) -> dict:
    return {"availability": "AVAILABLE", "total": current, "isEstimated": False,
            "comparison": {"current": current, "previous": previous, "changePercent": 50.0}, **extra}


def _roi_body(days: int = 14) -> dict:
    from datetime import date, timedelta

    trend = [
        {"date": (date(2026, 10, 4) + timedelta(days=offset)).isoformat(), "counts": {"taskCreations": 1, "meetingSchedules": 0, "crmUpdates": 2, "emailDrafts": 0},
         "minutesSaved": 25, "hoursSaved": 0.42, "moneySaved": 10.5, "currency": "USD", "isEstimated": True}
        for offset in range(days)
    ]
    return {
        "organization": {"id": ORG, "name": "Acme"},
        "asOf": "2026-10-17T06:10:00.000Z",
        "timezone": "Asia/Dhaka",
        "configuration": {"organizationId": ORG, "methodologyVersion": "1.0", "source": "PLATFORM_DEFAULT", "isEstimated": True,
                          "taskCreationMinutes": 15, "meetingSchedulingMinutes": 20, "crmUpdateMinutes": 5, "emailDraftMinutes": 10,
                          "hourlyLaborCost": 25, "currency": "USD", "updatedAt": None},
        "range": {"key": "30_DAYS", "start": "2026-09-17T18:00:00.000Z", "end": "2026-10-17T18:00:00.000Z", "days": 30},
        "cards": {
            "tasksAutomated": _card(12, 8),
            "meetingsAutoScheduled": _card(3, 2),
            "hoursSaved": {"availability": "AVAILABLE", "value": 5.9, "minutes": 354, "isEstimated": True, "comparison": {"current": 354, "previous": 240, "changePercent": 47.5}},
            "moneySaved": {"availability": "AVAILABLE", "amount": 147.5, "currency": "USD", "isEstimated": True, "comparison": {"current": 147.5, "previous": 100, "changePercent": 47.5}},
        },
        "projection": {"availability": "AVAILABLE", "period": "NEXT_30_DAYS", "method": "TRAILING_30_DAY_DAILY_AVERAGE", "historyDays": 30,
                       "projectedMinutesSaved": 354, "projectedHoursSaved": 5.9, "projectedMoneySaved": 147.5, "currency": "USD", "isEstimated": True},
        "savingsTrend": trend,
        "growthOverview": {"tasksAutomated": [{"date": t["date"], "value": 1} for t in trend], "meetingsAutoScheduled": []},
        "tasksByAgent": {"availability": "AVAILABLE", "total": 12, "averageScore": {"availability": "UNAVAILABLE", "value": None, "reason": "AGENT_SCORE_METHODOLOGY_NOT_CONFIGURED"},
                         "items": [{"agentId": "6aa51d409e98784ad526525a", "agentName": "Laura", "count": 12, "percentage": 100}]},
        "timeSavedByCategory": [],
        "savingsBreakdown": {"availability": "AVAILABLE", "currency": "USD", "isEstimated": True, "totalMinutesSaved": 354, "totalHoursSaved": 5.9, "totalMoneySaved": 147.5,
                             "items": [
                                 {"key": "TASK_CREATION", "label": "Task Creation", "availability": "AVAILABLE", "count": 12, "minutesPerAction": 15, "minutesSaved": 180, "hoursSaved": 3, "moneySaved": 75, "currency": "USD", "isEstimated": True},
                                 {"key": "FOLLOW_UP", "label": "Follow-Ups", "availability": "UNAVAILABLE", "count": None, "minutesSaved": None, "hoursSaved": None, "moneySaved": None, "currency": "USD", "isEstimated": True, "reason": "FOLLOW_UP_ACTIVITY_NOT_MODELLED"},
                             ]},
        "crmRevenue": {"provider": None, "groupBy": "stage", "currencies": [{"currency": "USD", "totalAmount": 42000, "dealCount": 4, "items": [{"key": "closedwon", "amount": 30000, "dealCount": 2}, {"key": "OPEN", "amount": 12000, "dealCount": 2}]}],
                       "attribution": "NONE", "notice": "CRM revenue is business pipeline data and is not included in money saved."},
    }


class BusinessContext(FakeContext):
    """FakeContext plus the organizer-facing routes, keyed by path."""

    def __init__(self, routes: dict[str, dict] | None = None, status: int | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.routes = routes if routes is not None else {ROI_PATH: _roi_body()}
        self.status = status
        self.user_calls: list[tuple[str, str, dict]] = []

    async def user_get(self, path: str, access_token: str, params=None) -> dict:
        self.user_calls.append((path, access_token, dict(params or {})))
        if self.status:
            raise BackendContextError(self.status, "refused")
        if path not in self.routes:
            raise BackendContextError(404, "unknown route")
        return self.routes[path]


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    svc = Service(tmp_path)
    svc.context = BusinessContext()
    app.dependency_overrides[get_backend_context_client] = lambda: svc.context
    yield svc
    app.dependency_overrides.clear()


def _asks(content: str = "Give me an ROI report for the last month") -> dict:
    return _request(content, requester=dict(REQUESTER))


def _roi_then_answer(reply: str = "**Headline:** your agents automated 12 tasks this month, up 50% - an estimated 5.9 hours and USD 147.50 saved.") -> ScriptedLLM:
    return ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("get_roi_dashboard", {"range": "30_DAYS"})]),
        _turn("CHAT", reply),
    ])


# ---------------------------------------------------------------------------
# Reading the dashboards
# ---------------------------------------------------------------------------


def test_an_roi_question_is_answered_from_the_roi_dashboard(service):
    service.llm = _roi_then_answer()
    token = _organizer_token()

    response = service.client.post(URL, headers=_authorized(token), json=_asks())
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["result"] == {"type": "MESSAGE"}
    assert "automated 12 tasks" in body["reply"]["content"]
    # Read through Main Backend's existing organizer route, as the organizer.
    assert service.context.user_calls == [(ROI_PATH, token, {"range": "30_DAYS"})]
    first, second = service.llm.calls
    assert "get_roi_dashboard" in str(first["tools"]) and "get_ai_workforce" in str(first["tools"])
    assert "Business data (read-only" in first["system"]
    facts = second["messages"][-1]
    assert facts["role"] == "tool"
    assert '"totalHoursSaved": 5.9' in facts["content"] and '"totalMoneySaved": 147.5' in facts["content"]
    assert "FOLLOW_UP_ACTIVITY_NOT_MODELLED" in facts["content"]  # UNAVAILABLE survives compaction
    assert "weeklyTrend" in facts["content"] and "growthOverview" not in facts["content"]


def test_the_general_conversation_framing_reaches_the_model(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Sales usually slow down when follow-ups slip. Here is what I'd try first...")])

    body = _ok(service, _asks("Sales have been slow lately, what do you think?"))

    assert body["result"] == {"type": "MESSAGE"}
    system = service.llm.calls[0]["system"]
    assert "is a conversation, not a request to prepare a task" in system
    assert "knowledgeable business partner" in system


def test_a_report_about_what_the_organization_did_is_not_withdrawn(service):
    service.llm = ScriptedLLM([_turn("CHAT", "This month we've automated 12 tasks and scheduled 3 meetings through your agents.")])

    body = _ok(service, _asks("How did we do this month?"))

    assert body["reply"]["content"].startswith("This month we've automated 12 tasks")


def test_lauras_own_claim_of_execution_is_still_withdrawn(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Done - I've scheduled the review meeting for Friday.")])

    body = _ok(service, _asks("Schedule the review"))

    assert "scheduled" not in body["reply"]["content"]


def test_every_dashboard_lookup_calls_its_route_with_bounded_parameters(service):
    service.context.routes = {
        "/api/v1/organizer-dashboard/summary": {"asOf": "x", "timezone": "Asia/Dhaka", "range": {"days": 30}, "cards": {"tasksToday": {"total": 4, "overdue": 1, "series": [{"date": "2026-10-17", "value": 4}]}}},
        "/api/v1/organizer-dashboard/task-overview": {"asOf": "x", "timezone": "Asia/Dhaka", "total": 9, "snapshot": {"total": 9, "overdue": 2}, "period": {"type": "THIS_WEEK", "counts": {"total": 9}, "series": [1, 2]}, "departmentBreakdown": [{"department": "SALES", "count": 5, "percentage": 55.6}]},
        "/api/v1/organizer-dashboard/top-priorities": {"asOf": "x", "items": [{"id": "t1", "title": "Call Acme", "priority": "HIGH", "isOverdue": True, "assignedToUserId": "u1", "subtasks": []}]},
        "/api/v1/agent-workforce/dashboard": {"range": {}, "measuredAt": "x", "summary": {"enabledAgents": 2}, "items": [{"name": "Laura", "type": "CHIEF_OF_STAFF", "organizationSettings": {"enabled": True, "approvalRequired": True}, "runtime": {"status": "IDLE", "runningJobs": 0}, "capacity": {"utilizationPercent": None}, "performance": {"jobsRun": 7, "succeededJobs": 7, "failedJobs": 0, "successRatePercent": 100, "proposals": {"total": 3}, "tasks": {"created": 2}}}]},
        "/api/v1/crm/analytics/revenue": {"groupBy": "month", "currencies": [{"currency": "EUR", "totalAmount": 5000, "dealCount": 1, "items": [{"key": "2026-10", "amount": 5000, "dealCount": 1}]}]},
    }
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[
            tool_call("get_business_overview", {"days": 400}),
            tool_call("get_task_overview", {}),
            tool_call("get_top_priorities", {"limit": 0}),
            tool_call("get_ai_workforce", {"days": 7}),
        ]),
        LLMTurn(content=None, tool_calls=[tool_call("get_crm_revenue", {"group_by": "month", "provider": "hubspot"})]),
        _turn("CHAT", "Here is the picture."),
    ])
    response = service.client.post(URL, headers=_authorized(), json=_asks("How is the business doing overall?"))
    assert response.status_code == 200, response.text

    by_path = {path: params for path, _, params in service.context.user_calls}
    assert by_path["/api/v1/organizer-dashboard/summary"] == {"days": 30}  # clamped to Main Backend's maximum
    assert by_path["/api/v1/organizer-dashboard/task-overview"] == {}
    assert by_path["/api/v1/organizer-dashboard/top-priorities"] == {"limit": 1}
    # 7 days back from context.currentTime (2026-10-17T06:10:00.100Z), as ISO instants.
    assert by_path["/api/v1/agent-workforce/dashboard"] == {"from": "2026-10-10T06:10:00.100Z", "to": "2026-10-17T06:10:00.100Z", "limit": 50}
    assert by_path["/api/v1/crm/analytics/revenue"] == {"groupBy": "month", "provider": "HUBSPOT"}
    answers = [m["content"] for m in service.llm.calls[2]["messages"] if m["role"] == "tool"]
    joined = "\n".join(answers)
    assert '"series"' not in joined  # chart data is dropped
    assert '"assignedToUserId"' not in joined and '"title": "Call Acme"' in joined
    assert '"successRatePercent": 100' in joined and '"EUR"' in joined


# ---------------------------------------------------------------------------
# The organizer's token
# ---------------------------------------------------------------------------


def test_without_the_organizer_token_the_dashboards_are_off(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Those numbers are in your Noltra ROI dashboard; here is what I can tell you.")])

    _ok(service, _asks())  # SECRET only: the queued JSON transport sends no token

    call = service.llm.calls[0]
    assert "get_roi_dashboard" not in str(call["tools"])
    assert "search_customers" in str(call["tools"])  # CRM and calendar lookups are unaffected
    assert "You cannot see the organizer's dashboards" in call["system"]
    assert service.context.user_calls == []


def test_without_main_backend_context_the_model_is_told_about_both(service):
    app.dependency_overrides[get_backend_context_client] = lambda: None
    service.llm = ScriptedLLM([_turn()])

    service.client.post(URL, headers=_authorized(), json=_asks())

    system = service.llm.calls[0]["system"]
    assert "You cannot see the CRM or the calendar" in system and "You cannot see the organizer's dashboards" in system


@pytest.mark.parametrize("token", [
    _organizer_token(user_id="6b0000000000000000000099"),  # another user
    _organizer_token(organization_id="6ab750484438958c8b717d99"),  # another organization
    _organizer_token(tokenType="refresh"),
    make_token(user_id=REQUESTER["userId"], organization_id=ORG),  # no tokenType
    _organizer_token(exp_delta=-5),  # expired
    _organizer_token(secret="not-main-backends-secret-but-long-enough"),
    "not-a-jwt",
])
def test_a_token_that_is_not_the_requesters_is_ignored(service, token):
    service.llm = ScriptedLLM([_turn()])

    response = service.client.post(URL, headers=_authorized(token), json=_asks())

    assert response.status_code == 200, response.text
    assert "get_roi_dashboard" not in str(service.llm.calls[0]["tools"])
    assert service.context.user_calls == []


def test_requester_token_accepts_only_bearer_tokens_it_can_verify(monkeypatch):
    request = {"requester": dict(REQUESTER), "organizationId": ORG}
    token = _organizer_token()
    assert requester_token(request, f"Bearer {token}") == token
    assert requester_token(request, f"bearer   {token}  ") == token
    assert requester_token(request, token) is None  # no scheme
    assert requester_token(request, f"Basic {token}") is None
    assert requester_token(request, None) is None
    assert requester_token({"requester": {"userId": "someone-else"}, "organizationId": ORG}, f"Bearer {token}") is None
    monkeypatch.setattr(settings, "jwt_access_secret", None)
    assert requester_token(request, f"Bearer {token}") is None  # cannot be verified: not used


def test_the_token_is_not_part_of_the_turn_fingerprint(service):
    service.llm = _roi_then_answer()
    first = service.client.post(URL, headers=_authorized(), json=_asks()).json()

    # Same turn retried without the header (or with a fresh token): a replay, not a conflict.
    replay = service.client.post(URL, headers=SECRET, json=_asks())
    again = service.client.post(URL, headers=_authorized(_organizer_token(exp_delta=7200)), json=_asks())

    assert replay.status_code == 200 and replay.json() == first
    assert again.status_code == 200 and again.json() == first
    assert len(service.llm.calls) == 2  # one model run; nothing re-generated
    assert len(service.context.user_calls) == 1


def test_the_token_never_reaches_the_model_or_the_reply(service):
    service.llm = _roi_then_answer()
    token = _organizer_token()

    body = service.client.post(URL, headers=_authorized(token), json=_asks()).json()

    assert token not in str(body)
    assert token not in str(service.llm.calls)  # neither in the prompt nor in a lookup result


def test_the_organizer_token_is_sent_as_a_bearer_on_the_organizer_route(main_backend):
    """The real client: the organizer route, Bearer auth, the public envelope unwrapped."""
    import asyncio

    import httpx

    from src.backend_context import BackendContextClient

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["headers"] = str(request.url), dict(request.headers)
        return httpx.Response(200, json={"success": True, "data": {"cards": {}}})

    client = BackendContextClient(base_url="https://main.test", secret="s", transport=httpx.MockTransport(handler))
    body = asyncio.run(client.user_get(ROI_PATH, "tok-123", {"range": "7_DAYS", "provider": None}))

    assert body == {"cards": {}}
    assert seen["url"] == "https://main.test/api/v1/roi-dashboard?range=7_DAYS"
    assert seen["headers"]["authorization"] == "Bearer tok-123"
    assert "x-ai-actions-secret" not in seen["headers"]


# ---------------------------------------------------------------------------
# Failures: explained, never guessed around
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status, expected", [
    (403, "only available to the organization's owner and admins"),
    (401, "session has expired"),
    (503, "unavailable right now"),
])
def test_a_refused_dashboard_is_explained_to_the_model(service, status, expected):
    service.context.status = status
    service.llm = _roi_then_answer("I can't read the ROI dashboard with your current role.")

    body = service.client.post(URL, headers=_authorized(), json=_asks()).json()

    facts = service.llm.calls[1]["messages"][-1]["content"]
    assert expected in facts and "Do not guess" in facts
    assert body["result"] == {"type": "MESSAGE"}


def test_a_promise_to_pull_the_numbers_is_nudged_into_the_lookup(service):
    service.llm = ScriptedLLM([
        _turn("CHAT", "Let me pull your ROI numbers for the last 30 days."),
        LLMTurn(content=None, tool_calls=[tool_call("get_roi_dashboard", {})]),
        _turn("CHAT", "Your agents automated 12 tasks; an estimated USD 147.50 saved."),
    ])

    token = _organizer_token()
    body = service.client.post(URL, headers=_authorized(token), json=_asks()).json()

    assert body["reply"]["content"].startswith("Your agents automated 12 tasks")
    assert service.context.user_calls == [(ROI_PATH, token, {"range": "30_DAYS"})]


# ---------------------------------------------------------------------------
# Compaction
# ---------------------------------------------------------------------------


def test_weekly_trend_sums_days_per_calendar_week():
    weeks = weekly_trend(_roi_body(days=14)["savingsTrend"])  # 2026-10-04 (Sunday) .. 2026-10-17

    assert [w["weekStarting"] for w in weeks] == ["2026-09-28", "2026-10-05", "2026-10-12"]
    assert [w["days"] for w in weeks] == [1, 7, 6]
    assert weeks[1] == {"weekStarting": "2026-10-05", "days": 7, "tasksAutomated": 7, "meetingsAutoScheduled": 0,
                        "crmUpdates": 14, "emailDrafts": 0, "hoursSaved": 2.94, "moneySaved": 73.5}
    assert weekly_trend([{"date": "not a date"}, "junk", None]) == []


def test_roi_compaction_keeps_what_the_model_needs_and_nothing_else():
    compact = compact_roi(_roi_body(days=90))

    assert compact["organization"] == "Acme" and compact["currency"] == "USD"
    assert compact["methodology"]["hourlyLaborCost"] == 25 and "updatedAt" not in compact["methodology"]
    assert compact["cards"]["moneySaved"]["amount"] == 147.5
    assert compact["projection"]["projectedMoneySaved"] == 147.5 and "historyDays" not in compact["projection"]
    assert compact["savingsByCategory"][1]["availability"] == "UNAVAILABLE" and compact["savingsByCategory"][1]["count"] is None
    assert compact["totals"] == {"totalMinutesSaved": 354, "totalHoursSaved": 5.9, "totalMoneySaved": 147.5}
    assert compact["tasksByAgent"]["items"] == [{"agentName": "Laura", "count": 12, "percentage": 100}]
    assert compact["tasksByAgent"]["averageScore"]["availability"] == "UNAVAILABLE"
    assert len(compact["weeklyTrend"]) == 14 and sum(w["days"] for w in compact["weeklyTrend"]) == 90
    assert compact["crmRevenue"]["currencies"][0]["totalAmount"] == 42000
    assert "never add it to money saved" in compact["rule"]
    import json
    assert len(json.dumps(compact)) < 8_000  # fits the lookup result budget whole, even for 90 days
    assert compact_roi(None)["cards"] == {} and compact_roi("nonsense")["weeklyTrend"] == []


def test_overview_and_workforce_compaction_drop_series_and_ids():
    overview = compact_overview({"asOf": "x", "cards": {"moneySaved": {"amount": 1, "series": [1, 2, 3]}, "junk": 5}})
    assert overview["cards"] == {"moneySaved": {"amount": 1}}

    workforce = compact_workforce({"summary": {"workingAgents": 1}, "items": [
        {"id": "a1", "name": "Sam", "type": "SALES", "runtime": {"status": "WORKING", "runningJobs": 1}, "performance": {"jobsRun": 3, "proposals": {"approved": 2}},
         "organizationSettings": {"enabled": True}, "capacity": {"utilizationPercent": 50}, "compliance": {"availability": "UNAVAILABLE"}},
    ]})
    assert workforce["summary"] == {"workingAgents": 1}
    assert workforce["agents"] == [{"name": "Sam", "type": "SALES", "enabled": True, "approvalRequired": None, "runtimeStatus": "WORKING",
                                    "runningJobs": 1, "utilizationPercent": 50, "jobsRun": 3, "proposals": {"approved": 2}}]


def test_main_backend_tokens_are_what_requester_token_expects():
    """The claims Main Backend signs (auth.service.ts issueTokens): sub, organizationId, role, sessionId, tokenType=access."""
    payload = {"sub": REQUESTER["userId"], "email": "owner@acme.test", "organizationId": ORG, "role": "OWNER",
               "sessionId": "6b0000000000000000000777", "tokenType": "access", "isPlatformAdmin": False, "exp": int(time.time()) + 900}
    token = jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")
    assert requester_token({"requester": dict(REQUESTER), "organizationId": ORG}, f"Bearer {token}") == token


EMAIL = "Subject: How to Become a Successful Setter\n\nHi [Name],\n\nYour first call has been scheduled for Friday. Ask open questions and listen.\n\nBest,\n[Your Name]"
KONGKON_DRAFT = {
    "id": "chat-draft-task-kongkon", "kind": "TASK", "status": "NEEDS_CLARIFICATION", "revision": 1,
    "payload": {"title": "Follow up with Kongkon"},
    "questions": [{"id": "task-due-date--on-2026-10-18", "field": "dueDate", "question": "What time on October 18, 2026 is the task due?", "inputType": "datetime", "required": True}],
}


def test_content_only_requests_are_answered_with_the_content(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Here are three ads to start from:", deliverable="Ad 1 - Headline: Stop losing leads\nBody: ...")])

    body = _ok(service, _asks("create marketing ads"))

    assert body["result"] == {"type": "MESSAGE"}
    assert body["reply"]["content"] == "Here are three ads to start from:\n\nAd 1 - Headline: Stop losing leads\nBody: ..."
    system = service.llm.calls[0]["system"]
    assert "Put the finished content" in system and "deliverable" in str(service.llm.calls[0]["tools"])


def test_an_email_draft_is_written_and_its_send_task_prepared_in_one_turn(service):
    """Mail drafting is both: the email now, in the reply, and a task to send it -
    a new task, even while an unrelated task draft is open and no draft_ref is given."""
    service.llm = ScriptedLLM([_turn(
        "TASK", "Here's a first draft. The task to send it is ready for your review.", "PROPOSAL",
        task={"title": "Send email: How to Become a Successful Setter", "department": "SALES"}, deliverable=EMAIL,
    )])

    body = _ok(service, _request("Draft an email about how to be a setter", requester=dict(REQUESTER), pendingDrafts=[KONGKON_DRAFT]))

    result = body["result"]
    assert result["type"] == "TASK_PROPOSAL"
    assert result["draftId"] != KONGKON_DRAFT["id"]  # new work, the Kongkon draft is untouched
    assert result["proposal"]["title"] == "Send email: How to Become a Successful Setter"
    assert result["proposal"]["description"] == f"Draft:\n{EMAIL}"
    # The email is in the reply whole; "has been scheduled" inside it is content, not a claim.
    assert body["reply"]["content"] == f"Here's a first draft. The task to send it is ready for your review.\n\n{EMAIL}"


def test_an_email_written_as_chat_also_gets_its_send_task(service):
    """The model only labels the content; the service prepares the task to send it."""
    service.llm = ScriptedLLM([_turn("CHAT", "Here's a first draft. Tell me who it's for and I'll tailor it.",
                                     deliverable=EMAIL, deliverable_kind="EMAIL")])

    body = _ok(service, _request("its about how to be a setter", requester=dict(REQUESTER), pendingDrafts=[KONGKON_DRAFT]))

    result = body["result"]
    assert result["type"] == "TASK_PROPOSAL" and result["draftId"] != KONGKON_DRAFT["id"]
    assert result["proposal"]["title"] == "Send email: How to Become a Successful Setter"  # from the Subject line
    assert result["proposal"]["description"] == f"Draft:\n{EMAIL}"
    assert body["reply"]["content"] == (
        "Here's a first draft. Tell me who it's for and I'll tailor it.\n\n"
        f"I've also prepared a task to send it, ready for your review.\n\n{EMAIL}"
    )


def test_content_attached_to_an_unrelated_open_draft_becomes_its_own_task(service):
    """Live: "its about how to be a setter" was read as answering the Kongkon follow-up."""
    service.llm = ScriptedLLM([_turn("TASK", "Here's the email.", "CLARIFICATION", draft_ref=KONGKON_DRAFT["id"],
                                     asked_fields=["dueDate"], task={"title": "Follow up with Kongkon"},
                                     deliverable=EMAIL, deliverable_kind="EMAIL", deliverable_title="Becoming a setter")])

    body = _ok(service, _request("its about how to be a setter", requester=dict(REQUESTER), pendingDrafts=[KONGKON_DRAFT]))

    result = body["result"]
    assert result["type"] == "TASK_PROPOSAL" and result["draftId"] != KONGKON_DRAFT["id"]
    assert result["proposal"]["title"] == "Send email: Becoming a setter"


@pytest.mark.parametrize("kind, title, department", [
    ("SOCIAL_POST", "Publish post: New product launch", "MARKETING"),
    ("AD", "Launch ad: New product launch", "MARKETING"),
])
def test_posts_and_ads_get_a_marketing_task(service, kind, title, department):
    service.llm = ScriptedLLM([_turn("CHAT", "Here you go.", deliverable="Big news: ...", deliverable_kind=kind, deliverable_title="New product launch")])

    proposal = _ok(service, _asks("Write a post about our new product"))["result"]["proposal"]

    assert proposal["title"] == title and proposal["department"] == department


def test_plans_and_ideas_stay_a_conversation(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Here's a plan:", deliverable="1. Pipeline review ...", deliverable_kind="OTHER")])

    body = _ok(service, _asks("make a sales plan for next quarter"))

    assert body["result"] == {"type": "MESSAGE"}
    assert body["reply"]["content"] == "Here's a plan:\n\n1. Pipeline review ..."


def test_dates_inside_requested_content_do_not_become_a_due_date_question(service):
    service.llm = ScriptedLLM([_turn("TASK", "Here's the invite email; the send task is ready for your review.", "PROPOSAL",
                                     draft_ref="NEW", task={"title": "Send email: Friday launch invite"}, deliverable="Join us on Friday!")])

    body = _ok(service, _asks("Write an email inviting customers to our launch on Friday"))

    assert body["result"]["type"] == "TASK_PROPOSAL"


def test_content_already_in_the_reply_is_not_repeated(service):
    service.llm = ScriptedLLM([_turn("CHAT", f"Here it is:\n\n{EMAIL}", deliverable=EMAIL)])

    body = _ok(service, _asks("Draft an email about how to be a setter, I'll send it myself"))

    assert body["reply"]["content"].count("Subject:") == 1


def test_a_task_whose_date_the_model_dropped_asks_for_it(service):
    """Live, the model once returned "pay the office rent on the 1st" with no due date."""
    service.llm = ScriptedLLM([_turn("TASK", "The task proposal is ready for your review.", "PROPOSAL", draft_ref="NEW", task={"title": "Pay the office rent"})])

    body = _ok(service, _asks("remind me to pay the office rent on the 1st"))

    assert body["result"]["type"] == "CLARIFICATION"
    assert [q["id"] for q in body["result"]["questions"]] == ["task-due-date"]


@pytest.mark.parametrize("content, dated", [
    ("pay rent on the 1st", True), ("by Friday", True), ("on Dec 1", True), ("on 3 March", True),
    ("by 2026-12-01", True), ("in 3 days", True), ("tomorrow", True), ("on 12/1", True),
    ("call Acme", False), ("I may need to call Acme", False), ("review the Q3 numbers", False), ("send 3 offers", False),
])
def test_date_mentions_are_recognised(content, dated):
    from src.chat_turn import _DATE_MENTION_RE

    assert bool(_DATE_MENTION_RE.search(content)) is dated


def test_an_email_written_into_the_reply_still_gets_its_send_task(service):
    """The model sometimes puts the email in `reply` and leaves `deliverable` empty."""
    service.llm = ScriptedLLM([_turn("CHAT", f"Here's a polished email draft for Kongkon:\n\n{EMAIL}")])

    body = _ok(service, _asks("draft a mail for him"))

    result = body["result"]
    assert result["type"] == "TASK_PROPOSAL"
    assert result["proposal"]["title"] == "Send email: How to Become a Successful Setter"
    assert result["proposal"]["description"] == f"Draft:\n{EMAIL}"
    assert body["reply"]["content"].count("Subject:") == 1


def test_the_answer_first_rule_reaches_the_model(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Bangladesh consumer products: an overview ...")])

    _ok(service, _asks("can you please share the market analysis??"))

    system = service.llm.calls[0]["system"]
    assert "Answer first, ask after." in system and "never gets another question" in system
