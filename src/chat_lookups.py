"""CRM and calendar grounding for AI chat turns.

Two ways a chat turn reads Main Backend's customer/calendar context:

1. **Model lookups.** For questions such as "what's going on with Acme?" or
   "when am I free on Friday?", the model may call read-only lookup tools
   (`LookupSession`). Results go back to the model as data. A customer's full
   context can only be loaded for an id a search returned during this turn.

2. **Deterministic checks before a meeting draft is assembled** (`prefetch`).
   These do not depend on the model choosing to look anything up:

   - every invitee named without an email address is searched in the CRM. The
     organizer must confirm a match - even a single one - before its email is
     used (`customer_question`). The confirmation is grounded: an address is
     only accepted later if it was offered in one of our own questions;
   - a date without a time becomes a choice of the free slots Main Backend
     suggests for that day (`slots_question`), never a slot invented here;
   - a newly chosen time that overlaps an existing event is held back with a
     warning and the day's free slots, unless the organizer keeps it anyway
     (`conflict_question`).

Any lookup failure leaves the turn exactly as it would be without lookups.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .action_payloads import clean_local_date, find_emails, human_date, human_time
from .backend_context import (
    BackendContextClient,
    BackendContextError,
    BusyEvent,
    CustomerCandidate,
    parse_customers,
    parse_events,
    parse_suggestions,
)

logger = logging.getLogger(__name__)

SEARCH_CUSTOMERS = "search_customers"
GET_CUSTOMER = "get_customer_context"
GET_AVAILABILITY = "get_calendar_availability"
LIST_EVENTS = "list_calendar_events"
LOOKUP_TOOLS = frozenset({SEARCH_CUSTOMERS, GET_CUSTOMER, GET_AVAILABILITY, LIST_EVENTS})

# Ids of questions this module asks. A pending draft carrying one of them is how
# a later turn knows the organizer was offered CRM matches or warned of a clash.
CRM_QUESTION_PREFIX = "invitee-crm-"
CONFLICT_QUESTION_ID = "meeting-start-conflict"
NONE_OF_THESE = "NONE"

_SEARCH_LIMIT = 10
_MAX_CHOICES = 6
_MAX_CALLS_PER_ROUND = 4
_MAX_RESULT_CHARS = 8_000
_MAX_AVAILABILITY_DAYS = 14
_MAX_EVENT_DAYS = 31
_DEFAULT_DURATION = 30


@dataclass(frozen=True)
class LookupScope:
    """Who and where a turn's lookups run for - ids from Main Backend's request only."""

    client: BackendContextClient
    organization_id: str
    requester_user_id: str
    timezone: str
    now: datetime

    @classmethod
    def from_request(cls, request: dict[str, Any], client: Any) -> "LookupScope | None":
        requester = request.get("requester") if isinstance(request.get("requester"), dict) else {}
        user_id = requester.get("userId")
        if client is None or not getattr(client, "configured", True) or not isinstance(user_id, str) or not user_id:
            return None
        return cls(
            client=client,
            organization_id=request["organizationId"],
            requester_user_id=user_id,
            timezone=request["context"]["effectiveTimezone"],
            now=datetime.fromisoformat(request["context"]["currentTime"]),
        )


def _local(instant: datetime, timezone: str) -> datetime:
    return instant.astimezone(ZoneInfo(timezone))


def local_day_bounds(local_date: str, timezone: str) -> tuple[datetime, datetime]:
    day = datetime.fromisoformat(local_date).replace(tzinfo=ZoneInfo(timezone))
    return day, day + timedelta(days=1)


def _time_label(instant: datetime, timezone: str) -> str:
    return human_time(_local(instant, timezone).strftime("%H:%M"))


def _range_label(start: datetime, end: datetime | None, timezone: str) -> str:
    return f"{_time_label(start, timezone)}–{_time_label(end, timezone)}" if end else _time_label(start, timezone)


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _dump(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= _MAX_RESULT_CHARS else text[: _MAX_RESULT_CHARS - 20] + '..."[truncated]"'


# ---------------------------------------------------------------------------
# Model lookup tools
# ---------------------------------------------------------------------------

_DATE = {"type": "string", "description": "YYYY-MM-DD, the organizer's local date"}

LOOKUP_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": SEARCH_CUSTOMERS,
            "description": "Search the organizer's CRM for customers by name, company, email, or phone. Read-only.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": GET_CUSTOMER,
            "description": (
                "Load one customer's profile, CRM summary, open tasks, upcoming meetings, recent calls, "
                "health and notes. Only for a customer id returned by search_customers in this turn, "
                "and only once the organizer has confirmed that customer. Read-only."
            ),
            "parameters": {"type": "object", "properties": {"customer_id": {"type": "string"}}, "required": ["customer_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": GET_AVAILABILITY,
            "description": f"Free meeting slots in the organizer's calendar from `date` through `to_date` (at most {_MAX_AVAILABILITY_DAYS} days). Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"date": _DATE, "to_date": _DATE, "duration_minutes": {"type": "integer", "description": "15 to 240, default 30"}},
                "required": ["date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": LIST_EVENTS,
            "description": f"Events in the organizer's calendar from `from_date` through `to_date` (at most {_MAX_EVENT_DAYS} days). Read-only.",
            "parameters": {"type": "object", "properties": {"from_date": _DATE, "to_date": _DATE}, "required": ["from_date", "to_date"]},
        },
    },
]


class LookupSession:
    """Executes the model's lookup calls for one turn and remembers which customer
    ids a search actually returned."""

    def __init__(self, scope: LookupScope) -> None:
        self.scope = scope
        self.customer_ids: set[str] = set()

    def _days(self, start_value: Any, end_value: Any, max_days: int) -> tuple[datetime, datetime] | None:
        start_date = clean_local_date(start_value)
        end_date = clean_local_date(end_value) or start_date
        if not start_date or not end_date or end_date < start_date:
            return None
        start, _ = local_day_bounds(start_date, self.scope.timezone)
        _, end = local_day_bounds(end_date, self.scope.timezone)
        if end - start > timedelta(days=max_days):
            return None
        return start, end

    async def execute(self, name: str, args: Any) -> str:
        args = args if isinstance(args, dict) else {}
        try:
            return _dump(await self._execute(name, args))
        except BackendContextError as exc:
            if exc.status == 404 and name == GET_CUSTOMER:
                return _dump({"error": "That customer was not found."})
            return _dump({"error": "This lookup is unavailable right now. Do not guess the answer."})

    async def _execute(self, name: str, args: dict[str, Any]) -> Any:
        scope = self.scope
        if name == SEARCH_CUSTOMERS:
            query = args.get("query")
            if not isinstance(query, str) or not query.strip():
                return {"error": "query is required."}
            body = await scope.client.search_customers(scope.organization_id, scope.requester_user_id, query, limit=_SEARCH_LIMIT)
            candidates, total = parse_customers(body)
            self.customer_ids.update(c.id for c in candidates)
            return {
                "total": total,
                "customers": [c.as_fact() for c in candidates],
                "rule": "Ask the organizer to confirm which customer they mean before relying on one, even when there is only one match.",
            }
        if name == GET_CUSTOMER:
            customer_id = args.get("customer_id")
            if customer_id not in self.customer_ids:
                return {"error": "Only a customer id returned by search_customers in this turn can be loaded."}
            body = await scope.client.get_customer(scope.organization_id, scope.requester_user_id, customer_id)
            return body.get("customer", {})
        if name == GET_AVAILABILITY:
            days = self._days(args.get("date"), args.get("to_date"), _MAX_AVAILABILITY_DAYS)
            if days is None:
                return {"error": f"Give date (and optionally to_date) as YYYY-MM-DD, at most {_MAX_AVAILABILITY_DAYS} days."}
            start, end = max(days[0], scope.now), days[1]
            if start >= end:
                return {"freeSlots": [], "note": "That period has already passed."}
            duration = args.get("duration_minutes") if isinstance(args.get("duration_minutes"), int) else _DEFAULT_DURATION
            body = await scope.client.get_availability(scope.organization_id, scope.requester_user_id, start, end, scope.timezone, duration_minutes=duration)
            slots = parse_suggestions(body)
            if slots is None:
                return {"availability": "UNAVAILABLE", "note": "Calendar availability is not available. This does not mean the organizer is free."}
            return {
                "timezone": scope.timezone,
                "freeSlots": [f"{_local(s, scope.timezone):%Y-%m-%d %H:%M}" + (f"-{_local(e, scope.timezone):%H:%M}" if e else "") for s, e in slots],
                "rule": "Offer only these slots; never invent another free time.",
            }
        if name == LIST_EVENTS:
            days = self._days(args.get("from_date"), args.get("to_date"), _MAX_EVENT_DAYS)
            if days is None:
                return {"error": f"Give from_date and to_date as YYYY-MM-DD, at most {_MAX_EVENT_DAYS} days apart."}
            body = await scope.client.list_calendar_events(scope.organization_id, scope.requester_user_id, *days, limit=100)
            events = parse_events(body)
            # Live Main Backend puts page/limit/total/pages at the top level for events.
            pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else body
            total = pagination.get("total")
            return {
                "timezone": scope.timezone,
                "total": total if isinstance(total, int) else len(events),
                "events": [
                    {"title": e.title, "start": f"{_local(e.start, scope.timezone):%Y-%m-%d %H:%M}", "end": f"{_local(e.end, scope.timezone):%Y-%m-%d %H:%M}"}
                    for e in events
                ],
            }
        return {"error": f"Unknown lookup {name}."}

    async def execute_round(self, calls: list[Any]) -> list[tuple[Any, str]]:
        calls = calls[:_MAX_CALLS_PER_ROUND]
        results = await asyncio.gather(*(self.execute(c.name, c.arguments) for c in calls))
        return list(zip(calls, results))


# ---------------------------------------------------------------------------
# Deterministic meeting checks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CustomerMatches:
    candidates: list[CustomerCandidate]
    total: int


@dataclass(frozen=True)
class DaySlots:
    local_date: str
    slots: list[tuple[datetime, datetime | None]]


@dataclass
class Prefetched:
    # Keyed by the lowercased name searched. A missing key means "not searched or
    # the search failed": the caller then asks for the email as before.
    customers: dict[str, CustomerMatches] = field(default_factory=dict)
    day_slots: DaySlots | None = None
    # Events overlapping `checked_start`; None when the check did not run.
    conflicts: list[BusyEvent] | None = None
    checked_start: str | None = None


async def _search(scope: LookupScope, name: str) -> CustomerMatches | None:
    try:
        body = await scope.client.search_customers(scope.organization_id, scope.requester_user_id, name, limit=_SEARCH_LIMIT)
    except BackendContextError:
        return None
    candidates, total = parse_customers(body)
    return CustomerMatches(candidates, total)


async def _day_slots(scope: LookupScope, local_date: str, timezone: str, duration: int) -> DaySlots | None:
    day_start, day_end = local_day_bounds(local_date, timezone)
    start = max(day_start, scope.now)
    if start >= day_end:
        return None
    try:
        body = await scope.client.get_availability(scope.organization_id, scope.requester_user_id, start, day_end, timezone, duration_minutes=duration)
    except BackendContextError:
        return None
    slots = parse_suggestions(body)
    if slots is None:
        return None
    return DaySlots(local_date, [(s, e) for s, e in slots if s > scope.now and day_start <= s < day_end])


async def _conflicts(scope: LookupScope, starts_at: datetime, duration: int) -> list[BusyEvent] | None:
    ends_at = starts_at + timedelta(minutes=duration)
    try:
        # Look back far enough to catch a long event that started earlier.
        body = await scope.client.list_calendar_events(scope.organization_id, scope.requester_user_id, starts_at - timedelta(hours=12), ends_at, limit=100)
    except BackendContextError:
        return None
    return [e for e in parse_events(body) if e.start < ends_at and e.end > starts_at]


async def prefetch(
    scope: LookupScope,
    *,
    names: list[str],
    timezone: str,
    local_date: str | None,
    local_time: str | None,
    starts_at: datetime | None,
    duration: int,
) -> Prefetched:
    names = list(dict.fromkeys(names))[:5]
    duration = duration if 1 <= duration <= 1_440 else _DEFAULT_DURATION
    check_clash = starts_at is not None and starts_at > scope.now
    want_slots = local_date is not None and (local_time is None or check_clash)

    async def nothing() -> None:
        return None

    searched, day_slots, conflicts = await asyncio.gather(
        asyncio.gather(*(_search(scope, n) for n in names)),
        _day_slots(scope, local_date, timezone, max(15, min(240, duration))) if want_slots else nothing(),
        _conflicts(scope, starts_at, duration) if check_clash else nothing(),
    )
    result = Prefetched(day_slots=day_slots, conflicts=conflicts)
    if check_clash:
        result.checked_start = starts_at.isoformat()
    for name, matches in zip(names, searched):
        if matches is not None:
            result.customers[name.lower()] = matches
    return result


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------


def _q(id: str, field_name: str, question: str, input_type: str, options: list[dict[str, str]] | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": id[:200], "field": field_name, "question": question[:1_000], "inputType": input_type, "required": True, "_grounded": True}
    if options:
        entry["options"] = options[:50]
    return entry


def customer_question(name: str, slug: str, matches: CustomerMatches) -> dict[str, Any]:
    """Ask the organizer to confirm a CRM match - also when there is just one."""
    with_email = [c for c in matches.candidates if c.email]
    if not matches.candidates:
        return _q(f"invitee-email-{slug}", "invitees", f"I couldn't find {name} in your CRM. What email address should be used to invite them?", "email")
    if len(matches.candidates) == 1:
        only = matches.candidates[0]
        if not only.email:
            return _q(f"invitee-email-{slug}", "invitees", f"I found {only.describe()} in your CRM, but there is no email address on file. What email address should be used to invite them?", "email")
        return _q(
            f"{CRM_QUESTION_PREFIX}{slug}",
            "invitees",
            f"I found {only.describe()} in your CRM. Is this the {name} you want to invite?",
            "choice",
            [{"label": f"Yes, invite {only.name}"[:200], "value": only.email}, {"label": "No, someone else", "value": NONE_OF_THESE}],
        )

    shown = matches.candidates[:_MAX_CHOICES]
    lines = "; ".join(f"{i}) {c.describe()}" + ("" if c.email else " - no email on file") for i, c in enumerate(shown, start=1))
    more = matches.total - len(shown)
    text = f'I found {matches.total} people matching "{name}" in your CRM: {lines}.'
    if more > 0:
        text += f" There are {more} more; tell me the company or email to narrow it down."
    text += " Which one do you want to invite?"
    options = [{"label": c.describe()[:200], "value": c.email} for c in shown if c.email]
    options.append({"label": "None of these", "value": NONE_OF_THESE})
    return _q(f"{CRM_QUESTION_PREFIX}{slug}", "invitees", text, "choice" if len(options) > 1 else "email", options if len(options) > 1 else None)


def _slot_options(local_date: str, slots: list[tuple[datetime, datetime | None]], timezone: str) -> list[dict[str, str]]:
    return [{"label": _range_label(s, e, timezone), "value": f"{local_date} {_local(s, timezone):%H:%M}"} for s, e in slots]


def slots_question(day: DaySlots, timezone: str, duration: int) -> dict[str, Any]:
    when = human_date(day.local_date)
    if not day.slots:
        return _q("meeting-start-time", "startsAt", f"I couldn't find a free {duration}-minute slot on {when} within your business hours. What time should the meeting start?", "datetime")
    times = _join([_time_label(s, timezone) for s, _ in day.slots])
    return _q(
        "meeting-start-time",
        "startsAt",
        f"On {when} you're free at {times} ({timezone}). Which time should the meeting start?",
        "choice",
        _slot_options(day.local_date, day.slots, timezone),
    )


def conflict_question(conflict: BusyEvent, local_date: str, local_time: str, timezone: str, day: DaySlots | None) -> dict[str, Any]:
    local_time = local_time[:5]
    what = f'"{conflict.title}"' if conflict.title else "another event"
    text = f"You already have {what} from {_range_label(conflict.start, conflict.end, timezone)} on {human_date(local_date)}, which overlaps {human_time(local_time)}."
    options: list[dict[str, str]] = []
    if day is not None and day.slots:
        text += f" You're free that day at {_join([_time_label(s, timezone) for s, _ in day.slots])}."
        options = _slot_options(day.local_date, day.slots, timezone)
    text += f' Which time should the meeting start? Or reply "keep {human_time(local_time)}" to keep it anyway.'
    options.append({"label": f"Keep {human_time(local_time)} anyway", "value": f"keep {local_date} {local_time}"})
    return _q(CONFLICT_QUESTION_ID, "startsAt", text, "choice", options)


_PUBLIC_KEYS = ("id", "field", "question", "inputType", "required", "options")


def public_question(question: dict[str, Any]) -> dict[str, Any]:
    return {key: question[key] for key in _PUBLIC_KEYS if key in question}


def is_grounded_question(question: dict[str, Any]) -> bool:
    return bool(question.get("_grounded"))


def offered_crm_emails(drafts: list[dict[str, Any]]) -> set[str]:
    """Addresses our own CRM-match questions offered on pending drafts. Only these
    CRM addresses can become invitees, and only after the organizer picks one."""
    emails: set[str] = set()
    for draft in drafts:
        for question in draft.get("questions") or []:
            if isinstance(question, dict) and str(question.get("id") or "").startswith(CRM_QUESTION_PREFIX):
                emails.update(e.lower() for e in find_emails(question.get("question") or ""))
    return emails


def offered_crm_matches(draft: dict[str, Any] | None) -> bool:
    """Whether this draft asked the organizer to confirm CRM matches - the only
    case in which the organizer can decline them."""
    return bool(draft) and any(isinstance(q, dict) and str(q.get("id") or "").startswith(CRM_QUESTION_PREFIX) for q in draft.get("questions") or [])


def warned_of_conflict(draft: dict[str, Any] | None) -> bool:
    return bool(draft) and any(isinstance(q, dict) and q.get("id") == CONFLICT_QUESTION_ID for q in draft.get("questions") or [])
