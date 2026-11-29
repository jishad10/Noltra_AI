"""Business data for AI chat turns: the organizer's own Noltra dashboards.

"How is my business doing?", "give me an ROI report", "which agent does the
most work?" need real numbers. They come from Main Backend's existing organizer
routes - the same ones the dashboards in the app read - called on behalf of the
organizer who is chatting:

    GET /api/v1/roi-dashboard?range=7_DAYS|30_DAYS|90_DAYS
    GET /api/v1/organizer-dashboard/summary?days=N
    GET /api/v1/organizer-dashboard/task-overview
    GET /api/v1/organizer-dashboard/top-priorities?limit=N
    GET /api/v1/agent-workforce/dashboard?from=...&to=...
    GET /api/v1/crm/analytics/revenue?groupBy=stage|month

These routes are organizer-facing: Main Backend authenticates the organizer's
own access token and applies their role (the ROI dashboard is for owners and
admins). On the streamed transport Main Backend forwards that token with the
chat turn as `Authorization: Bearer ...`. It is used only here, only for these
read-only GETs, and only after `requester_token` has verified that it belongs
to the turn's `requester.userId` and `organizationId`. It is never stored or
logged and is not part of the idempotency fingerprint. Without it these lookups
are not offered, and the model is told it cannot see the dashboards.

Responses are compacted for the model: daily series become weekly totals, ids
and chart-only fields are dropped, and every `UNAVAILABLE` value is kept as
such - never turned into zero.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import jwt

from .action_payloads import clean_local_date, parse_instant
from .backend_context import BackendContextError, utc_iso
from .config import settings

logger = logging.getLogger(__name__)

ROI_DASHBOARD = "get_roi_dashboard"
BUSINESS_OVERVIEW = "get_business_overview"
TASK_OVERVIEW = "get_task_overview"
TOP_PRIORITIES = "get_top_priorities"
AI_WORKFORCE = "get_ai_workforce"
CRM_REVENUE = "get_crm_revenue"
RECENT_CALLS = "list_recent_calls_and_meetings"
CALL_DETAILS = "get_call_or_meeting_details"
PENDING_FOLLOW_UPS = "list_pending_follow_ups"
CRM_RECORDS = "list_crm_records"
ATTENTION = "get_attention_report"
PIPELINE_DEALS = "list_pipeline_deals"
SUPPORT_TICKETS = "list_support_tickets"
BUSINESS_LOOKUP_TOOLS = frozenset({
    ROI_DASHBOARD, BUSINESS_OVERVIEW, TASK_OVERVIEW, TOP_PRIORITIES, AI_WORKFORCE, CRM_REVENUE,
    RECENT_CALLS, CALL_DETAILS, PENDING_FOLLOW_UPS, CRM_RECORDS, ATTENTION, SUPPORT_TICKETS, PIPELINE_DEALS,
})

# Plain-language progress labels for a streamed turn. Never arguments or results.
BUSINESS_LABELS = {
    ROI_DASHBOARD: "Pulling your ROI dashboard",
    BUSINESS_OVERVIEW: "Pulling your business overview",
    TASK_OVERVIEW: "Reviewing this week's tasks",
    TOP_PRIORITIES: "Checking your top priorities",
    AI_WORKFORCE: "Reviewing your AI workforce",
    CRM_REVENUE: "Reading your CRM pipeline",
    RECENT_CALLS: "Looking through your recent calls and meetings",
    CALL_DETAILS: "Reading the call notes",
    PENDING_FOLLOW_UPS: "Checking open follow-ups",
    CRM_RECORDS: "Reviewing your CRM records",
    ATTENTION: "Checking what needs your attention",
    PIPELINE_DEALS: "Reviewing your pipeline",
    SUPPORT_TICKETS: "Reviewing support tickets",
}

SOURCE_TYPES = ("CALL_TRANSCRIPT", "CALL_AUDIO", "GOOGLE_MEET", "ZOOM_MEETING", "USER_MESSAGE")
_RECENT_LIMIT = (1, 50, 10)
_RECORDS_LIMIT = (1, 100, 25)
_TICKETS_LIMIT = (1, 100, 20)
_MAX_ATTENTION_ITEMS = 15
TICKET_PRIORITIES = ("LOW", "MEDIUM", "HIGH", "URGENT")
_STALE_DAYS = (1, 365, 30)
_MAX_SEGMENTS = 12
_MAX_ACTIONS = 20
_NAME_PROPERTIES = ("dealname", "name", "Name", "firstname", "lastname", "email", "company", "amount", "Amount", "dealstage", "StageName",
                    "closedate", "CloseDate", "hs_object_id", "pipeline", "hubspot_owner_id", "OwnerId", "Probability", "hs_deal_stage_probability")

ROI_RANGES = ("7_DAYS", "30_DAYS", "90_DAYS")
_DEFAULT_ROI_RANGE = "30_DAYS"
_OVERVIEW_DAYS = (2, 30, 7)  # min, max, default (Main Backend's DashboardSummaryQueryDto)
_PRIORITY_LIMIT = (1, 20, 5)
_WORKFORCE_DAYS = (1, 30, 1)
_WORKFORCE_LIMIT = 50
_MAX_AGENTS = 20
_MAX_REVENUE_ITEMS = 12
_MAX_RESULT_CHARS = 8_000

_UNAVAILABLE_RULE = "UNAVAILABLE means the value is not measured - never report it as zero."

BUSINESS_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": ROI_DASHBOARD,
            "description": (
                "The organizer's ROI dashboard for the last 7, 30 or 90 days: measured automation (tasks automated, "
                "meetings auto-scheduled, CRM updates, email drafts) against the previous period, estimated hours and "
                "money saved, a 30-day projection, savings by category, tasks by AI agent, a weekly trend and CRM "
                "pipeline revenue. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {"range": {"type": "string", "enum": list(ROI_RANGES), "description": "Default 30_DAYS"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": BUSINESS_OVERVIEW,
            "description": (
                "The organizer's business overview: today's tasks and overdue count, meetings scheduled, and hours and "
                "money saved over the last `days` days, each compared with the period before. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {"days": {"type": "integer", "description": "2 to 30, default 7"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": TASK_OVERVIEW,
            "description": (
                "This week's tasks: total, completed, in progress, pending and overdue, against last week, "
                "with the breakdown by department. Read-only."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": TOP_PRIORITIES,
            "description": "The organizer's highest-priority open tasks right now. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "description": "1 to 20, default 5"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": AI_WORKFORCE,
            "description": (
                "What each AI agent did over the last `days` days: runs, success rate, proposals made, approved and "
                "executed, tasks created and completed, and whether it is enabled and working now. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {"days": {"type": "integer", "description": "1 to 30, default 1 (the last 24 hours)"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": CRM_REVENUE,
            "description": "CRM pipeline value and deal counts from the connected CRM, grouped by deal stage or by month, per currency. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {
                    "group_by": {"type": "string", "enum": ["stage", "month"], "description": "Default stage"},
                    "provider": {"type": "string", "enum": ["HUBSPOT", "SALESFORCE"], "description": "Only when the organizer named one"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": RECENT_CALLS,
            "description": (
                "The organizer's recorded calls and meetings, newest first, with who they were with and what the AI analysis found. "
                "Use it for 'my last call', 'what happened this week', or to review a customer's call history. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["CALL", "MEETING"], "description": "Omit for both"},
                    "limit": {"type": "integer", "description": "1 to 50, default 10"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": CALL_DETAILS,
            "description": (
                "One call or meeting in full: its summary, sentiment, customer health, notable quotes (objections, commitments, action items) "
                "and the tasks and meetings already proposed from it. `source_type` and `source_id` come from list_recent_calls_and_meetings. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source_type": {"type": "string", "enum": list(SOURCE_TYPES)},
                    "source_id": {"type": "string"},
                },
                "required": ["source_type", "source_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": PENDING_FOLLOW_UPS,
            "description": (
                "Calls and meetings where a follow-up was promised and is still open, newest first. "
                "Use it for missed follow-ups and 'who owes whom a response'. Read-only."
            ),
            "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "description": "1 to 50, default 10"}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": CRM_RECORDS,
            "description": (
                "Synced records of one object type from the connected CRM (deals, contacts, companies...), newest update first, with their key "
                "fields and when the CRM last updated them. `not_updated_for_days` keeps only records the CRM has not touched for that long - "
                "the way to find stale deals. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "object_type": {"type": "string", "description": "e.g. deals, contacts, companies (HubSpot) or Opportunity, Contact (Salesforce)"},
                    "provider": {"type": "string", "enum": ["HUBSPOT", "SALESFORCE"], "description": "Only when the organizer named one"},
                    "not_updated_for_days": {"type": "integer", "description": "1 to 365; omit to list the most recently updated records"},
                    "limit": {"type": "integer", "description": "1 to 100, default 25"},
                },
                "required": ["object_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ATTENTION,
            "description": (
                "What needs the organizer's attention right now, ranked URGENT / IMPORTANT / CAN_WAIT: overdue and due-soon tasks, "
                "follow-ups promised on calls and meetings that are still open, customers stuck in proposal or negotiation, CRM deals "
                "that went quiet or passed their close date, AI proposals waiting for approval, open support tickets and upcoming "
                "meetings - each with why it matters and the next step. Read-only."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": PIPELINE_DEALS,
            "description": (
                "The organization's sales pipeline as synced from HubSpot/Salesforce: each deal's name, amount, currency, stage, "
                "close date, owner, days since the CRM last updated it and whether an open deal is past its close date. "
                "`not_updated_for_days` keeps only stalled deals; `past_close_only` only overdue ones. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "open_only": {"type": "boolean", "description": "Default true"},
                    "not_updated_for_days": {"type": "integer", "description": "1 to 365"},
                    "past_close_only": {"type": "boolean"},
                    "limit": {"type": "integer", "description": "1 to 100, default 25"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": SUPPORT_TICKETS,
            "description": (
                "The organization's customer support tickets (problems customers reported), newest first: number, subject, priority, "
                "status, customer and age. Read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "open_only": {"type": "boolean", "description": "Default true: only tickets that still need action"},
                    "priority": {"type": "string", "enum": list(TICKET_PRIORITIES)},
                    "limit": {"type": "integer", "description": "1 to 100, default 20"},
                },
            },
        },
    },
]

BUSINESS_RULES = """

Business data (read-only, the organizer's own Noltra dashboards):
- get_roi_dashboard: the ROI dashboard for the last 7, 30 or 90 days - measured automation (tasks automated, meetings auto-scheduled, CRM updates, email drafts) against the previous period, estimated hours and money saved, a 30-day projection, savings by category, tasks by AI agent, a weekly trend and CRM pipeline revenue. Use it for any question about ROI, savings, value, automation or an ROI report.
- get_business_overview: today's tasks and overdue count, meetings scheduled, and hours and money saved over the last N days, each compared with the period before.
- get_task_overview: this week's tasks (total, completed, in progress, pending, overdue) against last week, and the breakdown by department.
- get_top_priorities: the organizer's highest-priority open tasks right now.
- get_ai_workforce: what each AI agent did over a period - runs, success rate, proposals and tasks.
- get_crm_revenue: CRM pipeline value and deal counts grouped by stage or by month, per currency.
- list_recent_calls_and_meetings and get_call_or_meeting_details: the organizer's recorded calls and meetings with the AI analysis of each (summary, sentiment, customer health, objections, commitments, action items, and what was already proposed from it). "What happened on my last call" = list, then details of the first. "Create tasks from my last call" = read the details, then prepare one task per action item that has no proposal yet (action plus more_work), each with the call's commitments in its description.
- list_pending_follow_ups: calls and meetings where a follow-up was promised and is still open. Use it for missed follow-ups and "who owes whom a response"; read the details of each to say who promised what.
- list_pipeline_deals: the synced sales pipeline (deals with amount, stage, close date, days since the last CRM update, past-close flag). "Which deals are at risk", "what's stalled", "pipeline review" = call it (e.g. not_updated_for_days 14, then past_close_only), list each risky deal with amount and stage, say the signal is the CRM update date (calls and emails are not linked to deals), and recommend a specific follow-up for each.
- list_crm_records: other synced CRM objects of one type (contacts, companies, tickets...) with key fields and the CRM's last update date.
- When the organizer asks how things are going, for numbers, for a report, or for advice that depends on their results, read the data first and answer from it; do not ask whether they want you to look it up. Quote numbers as returned, with their currency and period; call estimates estimates; say when a value is UNAVAILABLE instead of treating it as zero; never add CRM revenue to money saved or sum different currencies. An ROI report has a one-line headline, the key numbers against the previous period, what drove them (categories, agents), the projection, and two or three concrete recommendations.
- get_attention_report: Laura's own watch over the business - everything that needs attention now, already ranked urgent / important / can wait with the reason and next step. Use it first for "what should I focus on", "what needs my attention", "good morning", "anything I'm missing?", "what's falling behind?" and as the starting point of a daily brief; then go deeper with the other lookups where useful. Present it urgent first, name each item, and offer to prepare the work (tasks, follow-up emails, meetings) for the top ones.
- list_support_tickets: customer support tickets and their status, for questions about customer problems, complaints or support workload.
- If a lookup says the data is unavailable or not permitted, tell the organizer plainly and do not guess any numbers."""

NO_BUSINESS_RULE = """
- You cannot see the organizer's dashboards (ROI, savings, task statistics, AI agent performance, CRM revenue) in this conversation. Never state or estimate those numbers: say they are in the Noltra dashboards, and answer the rest of the question."""


# ---------------------------------------------------------------------------
# The organizer's token
# ---------------------------------------------------------------------------


def requester_token(request: dict[str, Any], authorization: str | None) -> str | None:
    """The organizer's access token from the turn's `Authorization` header, or
    None. Only a bearer token signed with Main Backend's JWT secret, of type
    `access`, issued to this turn's `requester.userId` in this `organizationId`,
    is used; anything else is ignored (and the dashboards stay off). Nothing
    about the token is logged."""
    if not isinstance(authorization, str):
        return None
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    if not settings.jwt_access_secret:
        logger.info("Organizer token ignored: JWT_ACCESS_SECRET is not configured, so it cannot be verified.")
        return None
    try:
        payload = jwt.decode(token, settings.jwt_access_secret, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.InvalidTokenError as exc:
        logger.warning("Organizer token ignored: %s", type(exc).__name__)
        return None
    requester = request.get("requester") if isinstance(request.get("requester"), dict) else {}
    if payload.get("tokenType") != "access":
        logger.warning("Organizer token ignored: not an access token.")
        return None
    if payload.get("sub") != requester.get("userId") or payload.get("organizationId") != request.get("organizationId"):
        logger.warning("Organizer token ignored: it was not issued to this turn's requester.")
        return None
    return token


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------


def _dump(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= _MAX_RESULT_CHARS else text[: _MAX_RESULT_CHARS - 20] + '..."[truncated]"'


def _bounded(value: Any, bounds: tuple[int, int, int]) -> int:
    low, high, default = bounds
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, int(value)))


async def execute_business_lookup(scope: Any, name: str, args: dict[str, Any]) -> str:
    """One business lookup for the model. `scope.access_token` is the verified
    organizer token; without it nothing is read."""
    token = getattr(scope, "access_token", None)
    if not token:
        return _dump({"error": "The organizer's dashboards are not available in this conversation. Do not guess any numbers."})
    try:
        if name == ROI_DASHBOARD:
            chosen = str(args.get("range") or _DEFAULT_ROI_RANGE).strip().upper()
            body = await scope.client.user_get("/api/v1/roi-dashboard", token, {"range": chosen if chosen in ROI_RANGES else _DEFAULT_ROI_RANGE})
            return _dump(compact_roi(body))
        if name == BUSINESS_OVERVIEW:
            body = await scope.client.user_get("/api/v1/organizer-dashboard/summary", token, {"days": _bounded(args.get("days"), _OVERVIEW_DAYS)})
            return _dump(compact_overview(body))
        if name == TASK_OVERVIEW:
            body = await scope.client.user_get("/api/v1/organizer-dashboard/task-overview", token, {})
            return _dump(compact_tasks(body))
        if name == TOP_PRIORITIES:
            body = await scope.client.user_get("/api/v1/organizer-dashboard/top-priorities", token, {"limit": _bounded(args.get("limit"), _PRIORITY_LIMIT)})
            return _dump(compact_priorities(body))
        if name == AI_WORKFORCE:
            days = _bounded(args.get("days"), _WORKFORCE_DAYS)
            params = {"from": utc_iso(scope.now - timedelta(days=days)), "to": utc_iso(scope.now), "limit": _WORKFORCE_LIMIT}
            body = await scope.client.user_get("/api/v1/agent-workforce/dashboard", token, params)
            return _dump(compact_workforce(body))
        if name == CRM_REVENUE:
            group_by = str(args.get("group_by") or "stage").strip().lower()
            provider = str(args.get("provider") or "").strip().upper()
            params = {"groupBy": group_by if group_by in ("stage", "month") else "stage", "provider": provider if provider in ("HUBSPOT", "SALESFORCE") else None}
            body = await scope.client.user_get("/api/v1/crm/analytics/revenue", token, params)
            return _dump(compact_revenue(body))
        if name == RECENT_CALLS:
            kind = str(args.get("kind") or "").strip().upper()
            params = {"limit": _bounded(args.get("limit"), _RECENT_LIMIT), "kind": kind if kind in ("CALL", "MEETING") else None}
            body = await scope.client.user_get("/api/v1/call-intelligence", token, params)
            return _dump(compact_sources(body, scope.now))
        if name == CALL_DETAILS:
            source_type = str(args.get("source_type") or "").strip().upper()
            source_id = str(args.get("source_id") or "").strip()
            if source_type not in SOURCE_TYPES or not source_id:
                return _dump({"error": "Give source_type and source_id exactly as list_recent_calls_and_meetings returned them."})
            path = f"/api/v1/call-intelligence/{quote(source_id, safe='')}/details"
            body = await scope.client.user_get(path, token, {"sourceType": source_type, "taskLimit": 20, "meetingLimit": 20})
            return _dump(compact_source_details(body))
        if name == PENDING_FOLLOW_UPS:
            body = await scope.client.user_get("/api/v1/calendar/follow-ups", token, {"status": "PENDING", "limit": _bounded(args.get("limit"), _RECENT_LIMIT)})
            return _dump(compact_follow_ups(body, scope.now))
        if name == CRM_RECORDS:
            object_type = str(args.get("object_type") or "").strip()
            if not object_type:
                return _dump({"error": "object_type is required, for example deals or contacts."})
            provider = str(args.get("provider") or "").strip().upper()
            stale_days = args.get("not_updated_for_days")
            params = {
                "objectType": object_type[:100],
                "provider": provider if provider in ("HUBSPOT", "SALESFORCE") else None,
                "limit": _bounded(args.get("limit"), _RECORDS_LIMIT),
                "updatedTo": utc_iso(scope.now - timedelta(days=_bounded(stale_days, _STALE_DAYS))) if isinstance(stale_days, (int, float)) and not isinstance(stale_days, bool) else None,
            }
            body = await scope.client.user_get("/api/v1/crm/records", token, params)
            return _dump(compact_records(body, scope.now, object_type, params["updatedTo"]))
        if name == ATTENTION:
            # Rule-based ranking: the chat model words the items itself, so a second
            # model pass in Main Backend would only add latency and cost.
            body = await scope.client.user_get("/api/v1/chief-of-staff/attention", token, {"ai": "false"})
            return _dump(compact_attention(body))
        if name == PIPELINE_DEALS:
            days = args.get("not_updated_for_days")
            params = {
                "stageCategory": None if args.get("open_only") is False else "OPEN",
                "notUpdatedForDays": _bounded(days, _STALE_DAYS) if isinstance(days, (int, float)) and not isinstance(days, bool) else None,
                "pastCloseOnly": "true" if args.get("past_close_only") is True else None,
                "limit": _bounded(args.get("limit"), _RECORDS_LIMIT),
            }
            body = await scope.client.user_get("/api/v1/crm/deals", token, params)
            return _dump(compact_deals(body))
        if name == SUPPORT_TICKETS:
            priority = str(args.get("priority") or "").strip().upper()
            params = {
                "openOnly": "false" if args.get("open_only") is False else "true",
                "priority": priority if priority in TICKET_PRIORITIES else None,
                "limit": _bounded(args.get("limit"), _TICKETS_LIMIT),
            }
            body = await scope.client.user_get("/api/v1/customer-support/tickets", token, params)
            return _dump(compact_tickets(body, scope.now))
    except BackendContextError as exc:
        if exc.status == 401:
            return _dump({"error": "The organizer's session has expired, so their dashboards can't be read right now. Ask them to sign in again. Do not guess any numbers."})
        if exc.status == 403:
            return _dump({"error": "This data is only available to the organization's owner and admins, and the organizer's role does not allow it. Tell them so. Do not guess any numbers."})
        return _dump({"error": "This data is unavailable right now. Do not guess the answer."})
    return _dump({"error": f"Unknown lookup {name}."})


# ---------------------------------------------------------------------------
# Compaction
# ---------------------------------------------------------------------------


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def compact_attention(body: Any) -> dict[str, Any]:
    source = _dict(body)
    items = []
    for raw in _list(source.get("items"))[:_MAX_ATTENTION_ITEMS]:
        item = _dict(raw)
        if not item.get("headline"):
            continue
        items.append({k: item[k] for k in ("urgency", "kind", "headline", "why", "recommendedAction") if item.get(k)})
    return {
        "summary": source.get("summary"),
        "counts": _dict(source.get("counts")),
        "items": items,
        "rule": "Present urgent items first. These come from the organizer's live data; never add items that are not listed.",
    }


def compact_deals(body: Any) -> dict[str, Any]:
    source = _dict(body)
    deals = [
        _pick(_dict(raw), ("name", "amount", "currency", "stage", "stageCategory", "closeDate", "ownerName", "daysSinceCrmUpdate", "pastCloseDate", "provider"))
        for raw in _list(source.get("items"))
    ]
    return {
        "deals": deals,
        "total": _dict(source.get("pagination")).get("total", len(deals)),
        "rule": "daysSinceCrmUpdate is the only activity signal for a deal. Never add amounts in different currencies.",
    }


def compact_tickets(body: Any, now: datetime) -> dict[str, Any]:
    source = _dict(body)
    tickets = []
    for raw in _list(source.get("items")):
        ticket = _dict(raw)
        tickets.append({
            **_pick(ticket, ("ticketNumber", "subject", "priority", "status", "category", "channel")),
            "openedDaysAgo": _days_since(ticket.get("createdAt"), now),
            "hasCustomer": bool(ticket.get("customerId")),
            "assigned": bool(ticket.get("assignedToUserId")),
        })
    return {"tickets": tickets, "total": _dict(source.get("pagination")).get("total", len(tickets))}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _pick(source: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: source[key] for key in keys if key in source}


def _without_ids(source: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in source.items() if k not in ("_id", "__v", "organizationId") and not k.endswith("Id")}


def _week_starting(day: str) -> str:
    value = date.fromisoformat(day)
    return (value - timedelta(days=value.weekday())).isoformat()


def weekly_trend(rows: list[Any]) -> list[dict[str, Any]]:
    """Daily ROI rows summed per calendar week (Monday first), in date order."""
    weeks: dict[str, dict[str, Any]] = {}
    for row in rows:
        row = _dict(row)
        day = clean_local_date(row.get("date"))
        if not day:
            continue
        key = _week_starting(day)
        week = weeks.setdefault(key, {
            "weekStarting": key, "days": 0, "tasksAutomated": 0, "meetingsAutoScheduled": 0,
            "crmUpdates": 0, "emailDrafts": 0, "hoursSaved": 0.0, "moneySaved": 0.0,
        })
        counts = _dict(row.get("counts"))
        week["days"] += 1
        week["tasksAutomated"] += int(_number(counts.get("taskCreations")))
        week["meetingsAutoScheduled"] += int(_number(counts.get("meetingSchedules")))
        week["crmUpdates"] += int(_number(counts.get("crmUpdates")))
        week["emailDrafts"] += int(_number(counts.get("emailDrafts")))
        week["hoursSaved"] = round(week["hoursSaved"] + _number(row.get("hoursSaved")), 2)
        week["moneySaved"] = round(week["moneySaved"] + _number(row.get("moneySaved")), 2)
    return [weeks[key] for key in sorted(weeks)]


def compact_revenue(body: Any) -> dict[str, Any]:
    source = _dict(body)
    currencies = []
    for entry in _list(source.get("currencies"))[:5]:
        entry = _dict(entry)
        currencies.append({
            **_pick(entry, ("currency", "totalAmount", "dealCount")),
            "items": [_pick(_dict(item), ("key", "amount", "dealCount")) for item in _list(entry.get("items"))[:_MAX_REVENUE_ITEMS]],
        })
    return {
        **_pick(source, ("provider", "groupBy", "from", "to", "availability", "reason", "attribution", "notice")),
        "currencies": currencies,
        "rule": "Pipeline value from the CRM, not money saved. Never sum different currencies.",
    }


def compact_roi(body: Any) -> dict[str, Any]:
    source = _dict(body)
    configuration = _dict(source.get("configuration"))
    breakdown = _dict(source.get("savingsBreakdown"))
    by_agent = _dict(source.get("tasksByAgent"))
    return {
        "organization": _dict(source.get("organization")).get("name"),
        "asOf": source.get("asOf"),
        "timezone": source.get("timezone"),
        "range": _pick(_dict(source.get("range")), ("key", "start", "end", "days")),
        "currency": configuration.get("currency"),
        "methodology": _pick(configuration, ("source", "taskCreationMinutes", "meetingSchedulingMinutes", "crmUpdateMinutes", "emailDraftMinutes", "hourlyLaborCost")),
        "cards": _dict(source.get("cards")),
        "projection": _pick(_dict(source.get("projection")), ("availability", "period", "method", "projectedHoursSaved", "projectedMoneySaved", "currency", "reason")),
        "savingsByCategory": [
            _pick(_dict(item), ("key", "label", "availability", "count", "minutesPerAction", "hoursSaved", "moneySaved", "reason"))
            for item in _list(breakdown.get("items") or source.get("timeSavedByCategory"))
        ],
        "totals": _pick(breakdown, ("totalMinutesSaved", "totalHoursSaved", "totalMoneySaved")),
        "tasksByAgent": {
            "availability": by_agent.get("availability"),
            "total": by_agent.get("total"),
            "items": [_without_ids(_dict(item)) for item in _list(by_agent.get("items"))[:_MAX_AGENTS]],
            "averageScore": by_agent.get("averageScore"),
        },
        "weeklyTrend": weekly_trend(_list(source.get("savingsTrend"))),
        "crmRevenue": compact_revenue(source.get("crmRevenue")),
        "rule": (
            "Measured counts are exact; hours and money saved are estimates from the methodology minutes and hourly labor cost - say so. "
            f"{_UNAVAILABLE_RULE} CRM revenue is pipeline data, not savings: never add it to money saved. comparison.changePercent null means there was nothing in the previous period."
        ),
    }


def compact_overview(body: Any) -> dict[str, Any]:
    source = _dict(body)
    cards = {name: {k: v for k, v in card.items() if k != "series"} for name, card in _dict(source.get("cards")).items() if isinstance(card, dict)}
    return {**_pick(source, ("asOf", "timezone", "range")), "cards": cards, "rule": f"Money and hours saved are estimates. {_UNAVAILABLE_RULE}"}


def compact_tasks(body: Any) -> dict[str, Any]:
    source = _dict(body)
    snapshot = _dict(source.get("snapshot"))
    period = {k: v for k, v in _dict(source.get("period")).items() if k != "series"}
    return {
        **_pick(source, ("asOf", "timezone")),
        "now": snapshot or {k: v for k, v in source.items() if k not in ("asOf", "timezone", "period", "series", "departmentBreakdown") and not isinstance(v, (dict, list))},
        "thisWeek": period,
        "departmentBreakdown": [_pick(_dict(item), ("department", "count", "percentage")) for item in _list(source.get("departmentBreakdown"))],
        "rule": _UNAVAILABLE_RULE,
    }


def compact_priorities(body: Any) -> dict[str, Any]:
    source = _dict(body)
    items = []
    for item in _list(source.get("items"))[:_PRIORITY_LIMIT[1]]:
        item = _dict(item)
        entry = {k: v for k, v in _without_ids(item).items() if not isinstance(v, (dict, list))}
        if isinstance(entry.get("description"), str):
            entry["description"] = entry["description"][:300]
        items.append(entry)
    return {"asOf": source.get("asOf"), "items": items}


def _days_since(value: Any, now: datetime) -> int | None:
    """Calendar days between `value` and now (UTC dates): yesterday is 1, today 0."""
    instant = parse_instant(value)
    return max(0, (now.astimezone(timezone.utc).date() - instant.astimezone(timezone.utc).date()).days) if instant is not None else None


def _source_of(item: dict[str, Any]) -> dict[str, Any]:
    source = _dict(item.get("source"))
    return {"type": source.get("type"), "id": source.get("id")} if source.get("id") else {}


def compact_sources(body: Any, now: datetime) -> dict[str, Any]:
    """The call-intelligence list: one line per call or meeting, newest first."""
    source = _dict(body)
    items = []
    for item in _list(source.get("items"))[:_RECENT_LIMIT[1]]:
        item = _dict(item)
        when = item.get("occurredAt") or item.get("startedAt") or item.get("scheduledAt") or item.get("createdAt")
        contact = _dict(item.get("contact"))
        entry = {
            "source": _source_of(item),
            **_pick(item, ("kind", "title", "status", "aiStatus", "direction", "platform", "durationSeconds", "fromNumber", "toNumber")),
            "when": when,
            "daysAgo": _days_since(when, now),
            "contact": _pick(contact, ("name", "email", "company")) or None,
            "participants": [p if isinstance(p, str) else _dict(p).get("name") for p in _list(item.get("participants"))[:10]] or None,
            "aiActions": _without_ids(_dict(item.get("aiActions") or item.get("actionSummary") or item.get("actions"))) or None,
        }
        items.append({k: v for k, v in entry.items() if v not in (None, {}, [])})
    return {
        "total": _dict(source.get("pagination")).get("total", _dict(source.get("summary")).get("totalSources")),
        "items": items,
        "rule": "Newest first. For what was said and decided, call get_call_or_meeting_details with the item's source type and id.",
    }


def compact_source_details(body: Any) -> dict[str, Any]:
    """One call or meeting: its analysis and what was proposed from it, without audio or transcript."""
    source = _dict(body)
    analysis = _dict(source.get("analysis"))
    segments = [
        _pick(_dict(s), ("category", "speaker", "text"))
        for s in _list(analysis.get("classifiedSegments"))[:_MAX_SEGMENTS]
    ]
    actions = []
    for action in _list(source.get("actions"))[:_MAX_ACTIONS]:
        action = _dict(action)
        payload = _dict(action.get("payload"))
        actions.append({
            **_pick(action, ("actionType", "status")),
            "title": payload.get("title"),
            "dueDate": payload.get("dueDate"),
            "startsAt": payload.get("startsAt"),
        })
    metadata = _dict(source.get("metadata"))
    participants = [p if isinstance(p, str) else _dict(p).get("name") for p in _list(metadata.get("participants"))[:20]]
    return {
        "source": _source_of(source),
        "metadata": {
            **_pick(metadata, ("title", "kind", "status", "platform", "direction", "occurredAt", "startedAt", "endedAt", "durationSeconds", "fromNumber", "toNumber", "customerName")),
            **({"participants": [p for p in participants if p]} if any(participants) else {}),
        },
        "summary": analysis.get("summary"),
        "sentiment": _dict(_dict(analysis.get("sentimentAnalysis")).get("score")) or None,
        "customerHealth": _dict(analysis.get("customerIntelligence")) or None,
        "patterns": _dict(analysis.get("patternDetection")) or None,
        "notableQuotes": segments,
        "alreadyProposed": actions,
        "rule": "Action items without a proposal in alreadyProposed are the ones still to prepare. Quote the call only from notableQuotes and summary.",
    }


def compact_follow_ups(body: Any, now: datetime) -> dict[str, Any]:
    source = _dict(body)
    items = []
    for item in _list(source.get("items"))[:_RECENT_LIMIT[1]]:
        item = _dict(item)
        items.append({
            "source": _source_of(item),
            **_pick(item, ("status", "detectionScore", "title", "customerName", "detectedAt")),
            "daysOpen": _days_since(item.get("detectedAt"), now),
        })
    return {
        "total": _dict(source.get("pagination")).get("total"),
        "items": items,
        "rule": "Each item is a call or meeting where a follow-up was promised and nothing has closed it. Read its details to say who promised what.",
    }


def compact_records(body: Any, now: datetime, object_type: str, not_updated_since: str | None) -> dict[str, Any]:
    source = _dict(body)
    items = []
    for record in _list(source.get("items"))[:_RECORDS_LIMIT[1]]:
        record = _dict(record)
        properties = _dict(record.get("properties"))
        shown = {k: v for k, v in properties.items() if k in _NAME_PROPERTIES and v not in (None, "")}
        if not shown:
            shown = {k: v for k, v in list(properties.items())[:8] if v not in (None, "") and not isinstance(v, (dict, list))}
        items.append({
            **_pick(record, ("provider", "objectType", "externalId", "providerUpdatedAt", "archived")),
            "daysSinceUpdate": _days_since(record.get("providerUpdatedAt"), now),
            "properties": shown,
        })
    return {
        "objectType": object_type,
        "notUpdatedSince": not_updated_since,
        "total": _dict(source.get("pagination")).get("total"),
        "items": items,
        "rule": "daysSinceUpdate is the CRM's own last-update date - the only activity signal available; say so when calling a deal stale or at risk.",
    }


def compact_workforce(body: Any) -> dict[str, Any]:
    source = _dict(body)
    agents = []
    for item in _list(source.get("items"))[:_MAX_AGENTS]:
        item = _dict(item)
        performance = _dict(item.get("performance"))
        agents.append({
            **_pick(item, ("name", "displayName", "type", "role", "title", "department", "status")),
            "enabled": _dict(item.get("organizationSettings")).get("enabled"),
            "approvalRequired": _dict(item.get("organizationSettings")).get("approvalRequired"),
            "runtimeStatus": _dict(item.get("runtime")).get("status"),
            "runningJobs": _dict(item.get("runtime")).get("runningJobs"),
            "utilizationPercent": _dict(item.get("capacity")).get("utilizationPercent"),
            **_pick(performance, ("jobsRun", "succeededJobs", "failedJobs", "successRatePercent", "averageProcessingTimeMs", "proposals", "tasks")),
        })
    return {
        **_pick(source, ("range", "measuredAt", "summary")),
        "agents": agents,
        "rule": f"Compliance, revenue attribution and queue depth are not measured for agents yet. {_UNAVAILABLE_RULE}",
    }
