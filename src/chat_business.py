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
from datetime import date, timedelta
from typing import Any

import jwt

from .action_payloads import clean_local_date
from .backend_context import BackendContextError, utc_iso
from .config import settings

logger = logging.getLogger(__name__)

ROI_DASHBOARD = "get_roi_dashboard"
BUSINESS_OVERVIEW = "get_business_overview"
TASK_OVERVIEW = "get_task_overview"
TOP_PRIORITIES = "get_top_priorities"
AI_WORKFORCE = "get_ai_workforce"
CRM_REVENUE = "get_crm_revenue"
BUSINESS_LOOKUP_TOOLS = frozenset({ROI_DASHBOARD, BUSINESS_OVERVIEW, TASK_OVERVIEW, TOP_PRIORITIES, AI_WORKFORCE, CRM_REVENUE})

# Plain-language progress labels for a streamed turn. Never arguments or results.
BUSINESS_LABELS = {
    ROI_DASHBOARD: "Pulling your ROI dashboard",
    BUSINESS_OVERVIEW: "Pulling your business overview",
    TASK_OVERVIEW: "Reviewing this week's tasks",
    TOP_PRIORITIES: "Checking your top priorities",
    AI_WORKFORCE: "Reviewing your AI workforce",
    CRM_REVENUE: "Reading your CRM pipeline",
}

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
]

BUSINESS_RULES = """

Business data (read-only, the organizer's own Noltra dashboards):
- get_roi_dashboard: the ROI dashboard for the last 7, 30 or 90 days - measured automation (tasks automated, meetings auto-scheduled, CRM updates, email drafts) against the previous period, estimated hours and money saved, a 30-day projection, savings by category, tasks by AI agent, a weekly trend and CRM pipeline revenue. Use it for any question about ROI, savings, value, automation or an ROI report.
- get_business_overview: today's tasks and overdue count, meetings scheduled, and hours and money saved over the last N days, each compared with the period before.
- get_task_overview: this week's tasks (total, completed, in progress, pending, overdue) against last week, and the breakdown by department.
- get_top_priorities: the organizer's highest-priority open tasks right now.
- get_ai_workforce: what each AI agent did over a period - runs, success rate, proposals and tasks.
- get_crm_revenue: CRM pipeline value and deal counts grouped by stage or by month, per currency.
- When the organizer asks how things are going, for numbers, for a report, or for advice that depends on their results, read the data first and answer from it; do not ask whether they want you to look it up. Quote numbers as returned, with their currency and period; call estimates estimates; say when a value is UNAVAILABLE instead of treating it as zero; never add CRM revenue to money saved or sum different currencies. An ROI report has a one-line headline, the key numbers against the previous period, what drove them (categories, agents), the projection, and two or three concrete recommendations.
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
