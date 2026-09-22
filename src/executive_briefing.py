"""Executive Briefing generation behind `POST /api/v1/ai/briefings/generate`
(AI Chief of Staff contract §4-§8).

Main Backend collects authorized facts and classifies each category as AVAILABLE,
PARTIAL, or UNAVAILABLE; this module never queries anything else. Generation has two
stages:

1. **Grounded draft (deterministic).** Every required section for the briefing type
   is built in the documented order from the supplied facts. Every item and every
   number references the facts it came from; decision cards come only from
   `actionProposals` facts and carry the fact's real Main Backend proposal id; an
   UNAVAILABLE category stays unavailable instead of becoming zero; PARTIAL data is
   labeled as partial.
2. **Narrative (LLM, optional).** The model may rewrite the overall and per-section
   summaries and add recommendation-only items. Its output is checked before use:
   references must be supplied facts from that section's categories, numbers in its
   prose must already appear in the draft or the facts, and execution claims are
   refused. Anything that fails a check is dropped and the grounded draft text stays.

`validate_briefing` re-checks the final response against the request; a failure is a
bug in this service and is reported as 422, never returned to Main Backend.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .action_payloads import parse_instant
from .assistant_reply import FACT_CATEGORIES, has_execution_claim
from .llm import LLMClient

logger = logging.getLogger(__name__)

NARRATIVE_TOOL_NAME = "submit_briefing_narrative"

AVAILABLE, PARTIAL, UNAVAILABLE = "AVAILABLE", "PARTIAL", "UNAVAILABLE"
SEVERITIES = ("INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL")
UNITS = ("COUNT", "PERCENT", "CURRENCY_USD", "MINUTES", "HOURS", "SCORE", "TEXT")
TRAJECTORIES = ("POSITIVE", "NEUTRAL", "NEGATIVE", "UNKNOWN")
_SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}
_SEVERITY_ALIASES = {"URGENT": "CRITICAL", "NORMAL": "MEDIUM", "MINOR": "LOW", "MAJOR": "HIGH"}

_CLOSED_TASK = {"DONE", "COMPLETED", "COMPLETE", "CLOSED", "CANCELLED", "CANCELED", "ARCHIVED"}
_COMPLETED_TASK = {"DONE", "COMPLETED", "COMPLETE", "CLOSED"}
_BLOCKED_TASK = {"BLOCKED", "ON_HOLD"}
_CANCELLED = {"CANCELLED", "CANCELED"}
_HIGH_PRIORITY = {"HIGH", "CRITICAL", "URGENT"}
# Main Backend platform billing is never the customer's business revenue (contract §6.9).
_PLATFORM_SOURCE_TYPES = {"PLATFORM_SUBSCRIPTION", "PLATFORM_BILLING", "SUBSCRIPTION", "NOLTRA_SUBSCRIPTION"}
_PLATFORM_SCOPES = {"PLATFORM", "PLATFORM_SUBSCRIPTION"}
_MAX_ITEMS = 20
_MAX_RECOMMENDATIONS_PER_SECTION = 3
_MAX_PROMPT_CHARS = 60_000

CATEGORY_LABELS = {
    "tasks": "Tasks", "meetings": "Meetings", "actionProposals": "Action proposals",
    "sourceAnalyses": "Source analyses", "agentActivity": "Agent activity", "sales": "Sales",
    "customers": "Customers", "support": "Support", "finance": "Finance", "vendors": "Vendors",
    "marketing": "Marketing", "productDesign": "Product/design", "roi": "ROI",
    "aiQuality": "AI quality", "strategicNotes": "Strategic notes",
}


class BriefingContractError(RuntimeError):
    """The generated briefing violates the output contract (a bug here: 422)."""


class BriefingModelError(RuntimeError):
    """The narrative model call failed (retryable: 503, or 429 when rate-limited)."""


# ---------------------------------------------------------------------------
# Input model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fact:
    id: str
    category: str
    source_type: str
    source_id: str
    captured_at: str
    data: dict[str, Any]


class BriefingInputs:
    """A validated request (camelCase dict) with parsed period and indexed facts."""

    def __init__(self, request: dict[str, Any]) -> None:
        self.request = request
        self.period = request["period"]
        self.tz = ZoneInfo(self.period["timezone"])
        self.start = parse_instant(self.period["start"])
        self.end = parse_instant(self.period["end"])
        supplied = request.get("facts") or {}
        self.availability: dict[str, str] = {}
        self.facts: dict[str, list[Fact]] = {}
        for category in FACT_CATEGORIES:
            entry = supplied.get(category) if isinstance(supplied.get(category), dict) else {}
            self.availability[category] = entry.get("availability") or UNAVAILABLE
            self.facts[category] = [
                Fact(i["id"], category, i["sourceType"], i["sourceId"], i["capturedAt"], i.get("data") or {})
                for i in entry.get("items") or []
            ]
        self.by_id = {f.id: f for facts in self.facts.values() for f in facts}
        self.proposal_ids = {f.source_id for f in self.facts["actionProposals"]}

    def local(self, instant: datetime) -> str:
        return f"{instant.astimezone(self.tz):%Y-%m-%d %H:%M} ({self.period['timezone']})"

    def in_period(self, instant: datetime | None) -> bool:
        return instant is not None and self.start <= instant < self.end


def canonical_input(request: dict[str, Any]) -> dict[str, Any]:
    """Everything that can change the logical briefing (contract §7), with omitted
    fact categories normalized to UNAVAILABLE. `generatedAt` is deliberately excluded:
    a queue retry legitimately carries a new one."""
    supplied = request.get("facts") or {}
    requester = request.get("requester") or {}
    return {
        "schemaVersion": request.get("schemaVersion"),
        "jobId": request.get("jobId"),
        "organizationId": request.get("organizationId"),
        "briefingType": request.get("briefingType"),
        "period": request.get("period"),
        "requester": {"userId": requester.get("userId"), "scopeHash": requester.get("scopeHash"), "language": requester.get("language")},
        "organization": request.get("organization"),
        "agents": request.get("agents") or [],
        "facts": {
            category: {
                "availability": (supplied.get(category) or {}).get("availability") or UNAVAILABLE,
                "items": (supplied.get(category) or {}).get("items") or [],
            }
            for category in FACT_CATEGORIES
        },
    }


# ---------------------------------------------------------------------------
# Fact field readers (fact `data` is open-ended; read common names defensively)
# ---------------------------------------------------------------------------


def _text(data: dict[str, Any], *keys: str, limit: int = 300) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:limit]
    return None


def _upper(data: dict[str, Any], *keys: str) -> str | None:
    value = _text(data, *keys, limit=64)
    return value.upper().replace(" ", "_") if value else None


def _instant(data: dict[str, Any], *keys: str) -> datetime | None:
    for key in keys:
        if (parsed := parse_instant(data.get(key))) is not None:
            return parsed
    return None


def _severity(value: str | None) -> str | None:
    if not value:
        return None
    value = _SEVERITY_ALIASES.get(value, value)
    return value if value in _SEVERITY_RANK else None


def _max_severity(*values: str | None) -> str | None:
    known = [v for v in values if v in _SEVERITY_RANK]
    return max(known, key=_SEVERITY_RANK.get) if known else None


def _title(fact: Fact) -> str:
    payload = fact.data.get("payload") if isinstance(fact.data.get("payload"), dict) else {}
    return (
        _text(fact.data, "title", "name", "label", "subject", "headline", "metric")
        or _text(payload, "title")
        or f"{fact.source_type.replace('_', ' ').title()} {fact.source_id}"
    )


def _task_status(fact: Fact) -> str | None:
    return _upper(fact.data, "status")


def _task_due(fact: Fact) -> datetime | None:
    return _instant(fact.data, "dueDate", "dueAt", "deadline")


def _is_open_task(fact: Fact) -> bool:
    return _task_status(fact) not in _CLOSED_TASK


def _is_platform_fact(fact: Fact) -> bool:
    scope = _upper(fact.data, "scope", "origin", "revenueScope")
    return fact.source_type.upper() in _PLATFORM_SOURCE_TYPES or scope in _PLATFORM_SCOPES


def _risk(fact: Fact) -> str | None:
    intelligence = fact.data.get("customerIntelligence") if isinstance(fact.data.get("customerIntelligence"), dict) else {}
    risk = _upper(fact.data, "riskLevel") or _upper(intelligence, "riskLevel")
    return risk if risk in {"LOW", "MEDIUM", "HIGH", "CRITICAL"} else None


_SOURCE_KIND = {"GOOGLE_MEET": "Google Meet", "ZOOM_MEETING": "Zoom meeting", "CALL_TRANSCRIPT": "call", "CALL_AUDIO": "call", "USER_MESSAGE": "chat message"}


def _source_kind(fact: Fact) -> str:
    """The analyzed source's own type (e.g. a Google Meet), not the fact's SOURCE_ANALYSIS type."""
    return _SOURCE_KIND.get(_upper(fact.data, "sourceType") or "", "source")


def _changed_at(fact: Fact) -> datetime | None:
    return _instant(fact.data, "completedAt", "executedAt", "analyzedAt", "occurredAt", "updatedAt", "endedAt")


# ---------------------------------------------------------------------------
# Selectors shared by metrics and sections
# ---------------------------------------------------------------------------


def open_tasks(inp: BriefingInputs) -> list[Fact]:
    return [f for f in inp.facts["tasks"] if _is_open_task(f)]


def overdue_tasks(inp: BriefingInputs) -> list[Fact]:
    return [f for f in open_tasks(inp) if (due := _task_due(f)) is not None and due < inp.start]


def due_in_period_tasks(inp: BriefingInputs) -> list[Fact]:
    return [f for f in open_tasks(inp) if inp.in_period(_task_due(f))]


def completed_in_period_tasks(inp: BriefingInputs) -> list[Fact]:
    return [f for f in inp.facts["tasks"] if _task_status(f) in _COMPLETED_TASK and inp.in_period(_instant(f.data, "completedAt", "updatedAt"))]


def meetings_in_period(inp: BriefingInputs) -> list[Fact]:
    return [
        f for f in inp.facts["meetings"]
        if inp.in_period(_instant(f.data, "startsAt", "startAt", "startTime")) and _upper(f.data, "status") not in _CANCELLED
    ]


def proposals_with_status(inp: BriefingInputs, *statuses: str) -> list[Fact]:
    return [f for f in inp.facts["actionProposals"] if _upper(f.data, "status") in statuses]


def executed_in_period_proposals(inp: BriefingInputs) -> list[Fact]:
    return [f for f in proposals_with_status(inp, "EXECUTED") if inp.in_period(_instant(f.data, "executedAt", "updatedAt"))]


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------


def _item_id(section_id: str, key: str) -> str:
    candidate = f"{section_id}-{key}"
    return candidate if len(candidate) <= 128 else f"{section_id}-{hashlib.sha256(key.encode()).hexdigest()[:24]}"


def _item(
    section_id: str,
    key: str,
    label: str,
    *,
    refs: list[str],
    detail: str | None = None,
    status: str | None = None,
    severity: str | None = None,
    value: int | float | None = None,
    unit: str | None = None,
    proposal_id: str | None = None,
    proposal_action: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"id": _item_id(section_id, key), "label": label[:300]}
    if detail:
        item["detail"] = detail[:2_000]
    if status:
        item["status"] = status[:64]
    if severity:
        item["severity"] = severity
    if value is not None and unit is not None:
        item["value"] = value
        item["unit"] = unit
    item["sourceRefs"] = list(dict.fromkeys(refs))
    item["recommendationOnly"] = proposal_action is None
    if proposal_id:
        item["proposalId"] = proposal_id
    if proposal_action:
        item["proposalAction"] = proposal_action
    return item


def _sorted(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda i: (-_SEVERITY_RANK.get(i.get("severity") or "INFO", 0), i["id"]))[:_MAX_ITEMS]


def _fact_value(fact: Fact) -> tuple[int | float | None, str | None]:
    """A number is copied only together with a unit the supplied fact states."""
    data = fact.data
    value = data.get("value")
    unit = _upper(data, "unit")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and unit in UNITS:
        return value, unit
    amount = data.get("amount")
    if isinstance(amount, (int, float)) and not isinstance(amount, bool) and _upper(data, "currency") == "USD":
        return amount, "CURRENCY_USD"
    return None, None


def generic_item(section_id: str, fact: Fact, *, label: str | None = None, detail: str | None = None) -> dict[str, Any]:
    value, unit = _fact_value(fact)
    return _item(
        section_id,
        fact.id,
        label or _title(fact),
        refs=[fact.id],
        detail=detail or _text(fact.data, "summary", "description", "detail", "note", "text", "derivation", limit=500),
        status=_upper(fact.data, "status"),
        severity=_severity(_upper(fact.data, "severity", "priority", "riskLevel")),
        value=value,
        unit=unit,
    )


def generic(*categories: str, keep: Callable[[Fact], bool] | None = None) -> Callable[[BriefingInputs, str], list[dict[str, Any]]]:
    def build(inp: BriefingInputs, section_id: str) -> list[dict[str, Any]]:
        return _sorted([
            generic_item(section_id, f)
            for category in categories
            for f in inp.facts[category]
            if not _is_platform_fact(f) and (keep is None or keep(f))
        ])

    return build


def focus_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    items = []
    for f in open_tasks(inp):
        due, priority = _task_due(f), _severity(_upper(f.data, "priority"))
        if due is not None and due < inp.start:
            items.append(_item(sid, f.id, _title(f), refs=[f.id], detail=f"Overdue: was due {inp.local(due)}", status="OVERDUE", severity=_max_severity(priority, "HIGH")))
        elif inp.in_period(due):
            items.append(_item(sid, f.id, _title(f), refs=[f.id], detail=f"Due {inp.local(due)}", status="DUE_IN_PERIOD", severity=priority or "MEDIUM"))
        elif _upper(f.data, "priority") in _HIGH_PRIORITY:
            items.append(_item(sid, f.id, _title(f), refs=[f.id], detail="High-priority open task", status=_task_status(f) or "OPEN", severity=priority or "HIGH"))
    for f in meetings_in_period(inp):
        starts = _instant(f.data, "startsAt", "startAt", "startTime")
        items.append(_item(sid, f.id, _title(f), refs=[f.id], detail=f"Meeting starts {inp.local(starts)}", status=_upper(f.data, "status") or "SCHEDULED", severity="INFO"))
    return _sorted(items)


def movement_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    """Changes recorded in the 24 hours before the period and during it."""
    window_start = inp.start - timedelta(hours=24)

    def moved(f: Fact) -> datetime | None:
        changed = _changed_at(f)
        return changed if changed is not None and window_start <= changed < inp.end else None

    items = []
    for f in inp.facts["tasks"]:
        if _task_status(f) in _COMPLETED_TASK and (at := moved(f)):
            items.append(_item(sid, f.id, f"Completed: {_title(f)}", refs=[f.id], detail=f"Completed {inp.local(at)}", status=_task_status(f), severity="INFO"))
    for f in inp.facts["meetings"]:
        status = _upper(f.data, "status")
        if status in {"COMPLETED", "ENDED", *_CANCELLED} and (at := moved(f)):
            items.append(_item(sid, f.id, f"Meeting {status.lower()}: {_title(f)}", refs=[f.id], detail=f"Updated {inp.local(at)}", status=status, severity="INFO"))
    for f in inp.facts["actionProposals"]:
        status = _upper(f.data, "status")
        if status in {"EXECUTED", "REJECTED", "FAILED", "APPROVED"} and (at := moved(f)):
            items.append(_item(sid, f.id, f"Proposal {status.lower()}: {_title(f)}", refs=[f.id], detail=f"Updated {inp.local(at)}", status=status, severity="HIGH" if status == "FAILED" else "INFO"))
    for f in inp.facts["sourceAnalyses"]:
        if at := moved(f):
            detail = _text(f.data, "summary", limit=500)
            items.append(_item(sid, f.id, f"Analyzed {_source_kind(f)}: {_title(f)}", refs=[f.id], detail=f"{detail} (this {_source_kind(f)} only)" if detail else f"Analyzed {inp.local(at)}", status="ANALYZED", severity="INFO"))
    return _sorted(items)


def _proposal_label(f: Fact) -> str:
    action_type = _upper(f.data, "actionType")
    kind = {"CREATE_TASK": "task", "SCHEDULE_MEETING": "meeting"}.get(action_type or "", "proposal")
    return f"{_title(f)} ({kind})"


def _first_open_question(f: Fact) -> str | None:
    for q in f.data.get("clarificationQuestions") or []:
        if isinstance(q, dict) and isinstance(q.get("question"), str) and q["question"].strip():
            return q["question"].strip()[:500]
    return None


def decision_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    """Executable cards only for real Main Backend proposals from the facts; the
    proposal id is the fact's `sourceId`, never generated here."""
    items = []
    for f in inp.facts["actionProposals"]:
        status = _upper(f.data, "status")
        priority = _severity(_upper(f.data, "priority", "severity"))
        if status == "PENDING":
            items.append(_item(sid, f.id, f"Approve: {_proposal_label(f)}", refs=[f.id], detail="Awaiting approval in Main Backend", status="PENDING", severity=priority or "MEDIUM", proposal_id=f.source_id, proposal_action="APPROVE"))
        elif status == "FAILED":
            error = _text(f.data, "error", "failureReason", limit=300)
            items.append(_item(sid, f.id, f"Retry: {_proposal_label(f)}", refs=[f.id], detail=f"Execution failed: {error}" if error else "Approved but execution failed", status="FAILED", severity="HIGH", proposal_id=f.source_id, proposal_action="RETRY"))
        elif status == "NEEDS_CLARIFICATION":
            question = _first_open_question(f)
            items.append(_item(sid, f.id, f"Answer open questions: {_proposal_label(f)}", refs=[f.id], detail=question or "Needs clarification before it can be approved", status="NEEDS_CLARIFICATION", severity=priority or "MEDIUM", proposal_id=f.source_id))
    return _sorted(items)


def next_day_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    window_end = inp.end + timedelta(hours=24)
    items = [i for i in decision_items(inp, sid) if i.get("status") == "NEEDS_CLARIFICATION"]
    for f in open_tasks(inp):
        due = _task_due(f)
        if due is not None and inp.end <= due < window_end:
            items.append(_item(sid, f.id, f"Prepare: {_title(f)}", refs=[f.id], detail=f"Due {inp.local(due)}", status="DUE_NEXT_DAY", severity=_severity(_upper(f.data, "priority")) or "MEDIUM"))
    return _sorted(items)


def _source_signal(sid: str, f: Fact, risk: str) -> dict[str, Any]:
    return _item(sid, f.id, f"Source-level signal: {_title(f)}", refs=[f.id], detail=f"Risk {risk} in this single {_source_kind(f)} only; not a customer-wide trend.", status=f"RISK_{risk}", severity=_severity(risk))


def client_health_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    items = [generic_item(sid, f) for f in inp.facts["customers"]]
    items += [_source_signal(sid, f, risk) for f in inp.facts["sourceAnalyses"] if (risk := _risk(f))]
    return _sorted(items)


def risk_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    items = [
        _item(sid, f.id, f"Overdue: {_title(f)}", refs=[f.id], detail=f"Was due {inp.local(_task_due(f))}", status="OVERDUE", severity=_max_severity(_severity(_upper(f.data, "priority")), "HIGH"))
        for f in overdue_tasks(inp)
    ]
    items += [_item(sid, f.id, f"Execution failed: {_proposal_label(f)}", refs=[f.id], status="FAILED", severity="HIGH") for f in proposals_with_status(inp, "FAILED")]
    items += [_source_signal(sid, f, risk) for f in inp.facts["sourceAnalyses"] if (risk := _risk(f)) in {"HIGH", "CRITICAL"}]
    items += [generic_item(sid, f) for f in inp.facts["customers"] if _risk(f) in {"HIGH", "CRITICAL"}]
    items += [generic_item(sid, f) for f in inp.facts["support"] if _severity(_upper(f.data, "severity", "priority")) in {"HIGH", "CRITICAL"} or f.data.get("escalated") is True]
    return _sorted(items)


def blocker_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    items = [
        generic_item(sid, f, detail=_text(f.data, "blockedReason", "blocker", "description", limit=500))
        for f in inp.facts["tasks"]
        if _task_status(f) in _BLOCKED_TASK or f.data.get("blocked") is True
    ]
    items += [generic_item(sid, f) for f in inp.facts["strategicNotes"] if _upper(f.data, "kind", "type") == "BLOCKER"]
    return _sorted(items)


def _count_item(sid: str, key: str, label: str, facts: list[Fact], *, partial: bool, severity: str = "INFO") -> list[dict[str, Any]]:
    # A zero has no contributing fact to reference; the section summary states it.
    if not facts:
        return []
    return [_item(sid, key, f"{label} (partial data)" if partial else label, refs=[f.id for f in facts], value=len(facts), unit="COUNT", severity=severity)]


def count_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    partial = {c: inp.availability[c] == PARTIAL for c in ("tasks", "meetings", "actionProposals")}
    return (
        _count_item(sid, "open-tasks", "Open tasks", open_tasks(inp), partial=partial["tasks"])
        + _count_item(sid, "tasks-completed", "Tasks completed in period", completed_in_period_tasks(inp), partial=partial["tasks"])
        + _count_item(sid, "overdue-tasks", "Overdue tasks", overdue_tasks(inp), partial=partial["tasks"], severity="HIGH")
        + _count_item(sid, "meetings-in-period", "Meetings in period", meetings_in_period(inp), partial=partial["meetings"])
        + _count_item(sid, "pending-approvals", "Proposals awaiting approval", proposals_with_status(inp, "PENDING"), partial=partial["actionProposals"])
        + _count_item(sid, "failed-executions", "Failed executions", proposals_with_status(inp, "FAILED"), partial=partial["actionProposals"], severity="HIGH")
    )


def completed_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    items = [
        _item(sid, f.id, _title(f), refs=[f.id], detail=f"Completed {inp.local(_instant(f.data, 'completedAt', 'updatedAt'))}", status=_task_status(f), severity="INFO")
        for f in completed_in_period_tasks(inp)
    ]
    for f in inp.facts["meetings"]:
        if _upper(f.data, "status") in {"COMPLETED", "ENDED"} and inp.in_period(_instant(f.data, "endedAt", "startsAt", "startAt")):
            items.append(_item(sid, f.id, _title(f), refs=[f.id], detail="Meeting held", status=_upper(f.data, "status"), severity="INFO"))
    return _sorted(items)


def _progress_item(sid: str, key: str, label: str, done: list[Fact], total: list[Fact]) -> list[dict[str, Any]]:
    if not total:
        return []
    percent = round(len(done) * 100 / len(total), 1)
    return [_item(sid, key, label, refs=[f.id for f in total], detail=f"{len(done)} of {len(total)} completed", value=percent, unit="PERCENT", severity="INFO")]


def priority_alignment_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    high = [f for f in inp.facts["tasks"] if _upper(f.data, "priority") in _HIGH_PRIORITY and _task_status(f) not in _CANCELLED]
    done = [f for f in high if _task_status(f) in _COMPLETED_TASK]
    return _progress_item(sid, "high-priority-completion", "High-priority tasks completed", done, high)


def delivery_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    due = [f for f in inp.facts["tasks"] if inp.in_period(_task_due(f)) and _task_status(f) not in _CANCELLED]
    done = [f for f in due if _task_status(f) in _COMPLETED_TASK]
    return _progress_item(sid, "tasks-due-completion", "Tasks due in period completed", done, due) + completed_items(inp, sid)


def _assignee(fact: Fact) -> str:
    assignee = fact.data.get("assignee") if isinstance(fact.data.get("assignee"), dict) else {}
    return _text(fact.data, "assigneeName", "assignedToName", "ownerName") or _text(assignee, "name") or "Unassigned"


def accountability_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    groups: dict[str, list[Fact]] = {}
    for f in overdue_tasks(inp):
        groups.setdefault(_assignee(f), []).append(f)
    return _sorted([
        _item(sid, f"owner-{hashlib.sha256(name.encode()).hexdigest()[:12]}", name, refs=[f.id for f in facts], detail="Overdue open tasks", value=len(facts), unit="COUNT", severity="HIGH")
        for name, facts in groups.items()
    ])


def escalation_items(inp: BriefingInputs, sid: str) -> list[dict[str, Any]]:
    items = [_item(sid, f.id, f"Execution failed: {_proposal_label(f)}", refs=[f.id], detail="Retry or reject it from CEO Action Items", status="FAILED", severity="HIGH") for f in proposals_with_status(inp, "FAILED")]
    items += [generic_item(sid, f) for f in inp.facts["support"] if f.data.get("escalated") is True or _severity(_upper(f.data, "severity", "priority")) in {"HIGH", "CRITICAL"}]
    return _sorted(items)


_SHIFT_KINDS = {"STRATEGIC_SHIFT", "STRATEGY", "PIVOT"}


# ---------------------------------------------------------------------------
# Section tables (contract §5: stable IDs, documented order)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SectionSpec:
    id: str
    title: str
    kind: str
    categories: tuple[str, ...]
    build: Callable[[BriefingInputs, str], list[dict[str, Any]]]
    empty_text: str
    note: str = ""


_AGENT_NOTE = " The agent catalog lists assignable agents only; it is not evidence of uptime, health, or workload."

SECTION_SPECS: dict[str, tuple[SectionSpec, ...]] = {
    "TODAY": (
        SectionSpec("primary_focus", "Today's Primary Focus", "LIST", ("tasks", "meetings"), focus_items, "No overdue, due-today, or high-priority open tasks and no meetings today."),
        SectionSpec("overnight_movements", "Overnight Movements", "LIST", ("tasks", "meetings", "actionProposals", "sourceAnalyses"), movement_items, "No recorded changes since the previous day."),
        SectionSpec("ceo_action_items", "CEO Action Items", "DECISION_CARDS", ("actionProposals",), decision_items, "No proposals are awaiting a decision."),
        SectionSpec("pipeline_revenue", "Pipeline & Revenue", "METRIC_GRID", ("sales",), generic("sales"), "No pipeline or revenue records."),
        SectionSpec("client_health", "Client Health", "LIST", ("customers", "sourceAnalyses"), client_health_items, "No customer health records."),
        SectionSpec("operational_status", "Operational Status", "AGENT_CARDS", ("agentActivity",), generic("agentActivity"), "No agent activity records.", _AGENT_NOTE),
        SectionSpec("financial_pulse", "Financial Pulse", "METRIC_GRID", ("finance",), generic("finance"), "No finance records."),
        SectionSpec("vendor_accountability", "Vendor Accountability", "LIST", ("vendors",), generic("vendors"), "No vendor records."),
        SectionSpec("marketing_growth", "Marketing & Growth", "METRIC_GRID", ("marketing",), generic("marketing"), "No marketing records."),
        SectionSpec("design_status", "Design Status", "LIST", ("productDesign",), generic("productDesign"), "No product or design records."),
        SectionSpec("ceo_notes", "CEO Notes", "TEXT", ("strategicNotes",), generic("strategicNotes"), "No notes."),
    ),
    "TEAM_CHALLENGES": (
        SectionSpec("completed_milestones", "Completed Milestones", "LIST", ("tasks", "meetings"), completed_items, "Nothing was completed in this period."),
        SectionSpec("ceo_action_items", "CEO Action Items", "DECISION_CARDS", ("actionProposals",), decision_items, "No proposals are awaiting a decision."),
        SectionSpec("next_day_decisions", "Next-Day Decisions", "DECISION_CARDS", ("actionProposals", "tasks"), next_day_items, "Nothing needs a decision or preparation for the next day."),
        SectionSpec("key_risks", "Key Risks", "LIST", ("tasks", "actionProposals", "sourceAnalyses", "customers", "support"), risk_items, "No risks were found."),
        SectionSpec("strategic_blockers", "Strategic Blockers", "LIST", ("tasks", "strategicNotes"), blocker_items, "No blocked work was recorded."),
        SectionSpec("financial_movements", "Financial Movements", "METRIC_GRID", ("finance",), generic("finance"), "No finance records."),
        SectionSpec("operational_metrics", "Operational Metrics", "METRIC_GRID", ("tasks", "meetings", "actionProposals"), count_items, "Every tracked count is zero."),
        SectionSpec("vendor_performance", "Vendor Performance", "LIST", ("vendors",), generic("vendors"), "No vendor records."),
        SectionSpec("priority_alignment", "Priority Alignment", "PROGRESS", ("tasks",), priority_alignment_items, "There are no high-priority tasks."),
        SectionSpec("team_accountability", "Team Accountability", "LIST", ("tasks",), accountability_items, "No one has overdue open tasks."),
        SectionSpec("escalations", "Escalations", "LIST", ("actionProposals", "support"), escalation_items, "No escalations."),
        SectionSpec("ceo_notes", "CEO Notes", "TEXT", ("strategicNotes",), generic("strategicNotes"), "No notes."),
    ),
    "WEEKLY_REVIEW": (
        SectionSpec("executive_summary", "Executive Summary", "TEXT", ("tasks", "meetings", "actionProposals", "sourceAnalyses"), count_items, "Every tracked count is zero."),
        SectionSpec("roi_efficiency", "ROI & Efficiency", "METRIC_GRID", ("roi",), generic("roi"), "No ROI records."),
        SectionSpec("sales_revenue", "Sales & Revenue", "METRIC_GRID", ("sales",), generic("sales"), "No sales records."),
        SectionSpec("client_health", "Client Health", "LIST", ("customers", "sourceAnalyses"), client_health_items, "No customer health records."),
        SectionSpec("delivery_milestones", "Delivery Milestones", "PROGRESS", ("tasks", "meetings"), delivery_items, "No tasks were due and nothing was completed in this period."),
        SectionSpec("marketing_growth", "Marketing & Growth", "METRIC_GRID", ("marketing",), generic("marketing"), "No marketing records."),
        SectionSpec("product_creative", "Product & Creative", "LIST", ("productDesign",), generic("productDesign"), "No product or creative records."),
        SectionSpec("ai_system_health", "AI System Health", "AGENT_CARDS", ("agentActivity", "aiQuality"), generic("agentActivity", "aiQuality"), "No agent activity or AI quality records.", _AGENT_NOTE),
        SectionSpec("financial_movements", "Financial Movements", "METRIC_GRID", ("finance",), generic("finance"), "No finance records."),
        SectionSpec("vendor_performance", "Vendor Performance", "LIST", ("vendors",), generic("vendors"), "No vendor records."),
        SectionSpec("strategic_shift", "Strategic Shift", "TEXT", ("strategicNotes",), generic("strategicNotes", keep=lambda f: _upper(f.data, "kind", "type") in _SHIFT_KINDS), "No strategic shift was recorded."),
        SectionSpec("ceo_notes", "CEO Notes", "TEXT", ("strategicNotes",), generic("strategicNotes"), "No notes."),
    ),
}

REQUIRED_SECTION_IDS = {kind: tuple(spec.id for spec in specs) for kind, specs in SECTION_SPECS.items()}


def section_availability(inp: BriefingInputs, categories: tuple[str, ...]) -> str:
    values = {inp.availability[c] for c in categories}
    if values == {AVAILABLE}:
        return AVAILABLE
    if values == {UNAVAILABLE}:
        return UNAVAILABLE
    return PARTIAL


def _labels(categories: list[str]) -> str:
    return ", ".join(CATEGORY_LABELS[c] for c in categories)


def partial_caveat(inp: BriefingInputs, spec: SectionSpec) -> str:
    partial = [c for c in spec.categories if inp.availability[c] == PARTIAL]
    missing = [c for c in spec.categories if inp.availability[c] == UNAVAILABLE]
    parts = []
    if partial:
        parts.append(f"Partial data ({_labels(partial)}): covers only the supplied records, not the whole organization.")
    if missing:
        parts.append(f"Not supplied: {_labels(missing)}.")
    return " ".join(parts)


def _section_summary(inp: BriefingInputs, spec: SectionSpec, availability: str, items: list[dict[str, Any]]) -> str:
    if availability == UNAVAILABLE:
        return f"Not supplied: {_labels(list(spec.categories))}. This section is unavailable.{spec.note}"
    if items:
        noun = "item" if len(items) == 1 else "items"
        base = f"{len(items)} {noun} from the supplied facts."
    elif availability == AVAILABLE:
        base = spec.empty_text
    else:
        base = "Nothing found in the supplied records."
    caveat = partial_caveat(inp, spec) if availability == PARTIAL else ""
    return " ".join(p for p in (base, caveat, spec.note.strip()) if p)


# ---------------------------------------------------------------------------
# Headline metrics
# ---------------------------------------------------------------------------

_HEADLINES: dict[str, tuple[tuple[str, str, str, Callable[[BriefingInputs], list[Fact]], str], ...]] = {
    "TODAY": (
        ("tasks_due_today", "Tasks due today", "tasks", due_in_period_tasks, "MEDIUM"),
        ("overdue_tasks", "Overdue tasks", "tasks", overdue_tasks, "HIGH"),
        ("meetings_today", "Meetings today", "meetings", meetings_in_period, "INFO"),
        ("pending_approvals", "Proposals awaiting approval", "actionProposals", lambda inp: proposals_with_status(inp, "PENDING"), "MEDIUM"),
    ),
    "TEAM_CHALLENGES": (
        ("tasks_completed", "Tasks completed", "tasks", completed_in_period_tasks, "INFO"),
        ("overdue_tasks", "Overdue tasks", "tasks", overdue_tasks, "HIGH"),
        ("pending_approvals", "Proposals awaiting approval", "actionProposals", lambda inp: proposals_with_status(inp, "PENDING"), "MEDIUM"),
        ("failed_executions", "Failed executions", "actionProposals", lambda inp: proposals_with_status(inp, "FAILED"), "HIGH"),
    ),
    "WEEKLY_REVIEW": (
        ("tasks_completed", "Tasks completed", "tasks", completed_in_period_tasks, "INFO"),
        ("meetings_in_period", "Meetings this week", "meetings", meetings_in_period, "INFO"),
        ("proposals_executed", "Proposals executed", "actionProposals", executed_in_period_proposals, "INFO"),
        ("pending_approvals", "Proposals awaiting approval", "actionProposals", lambda inp: proposals_with_status(inp, "PENDING"), "MEDIUM"),
    ),
}


def headline_metrics(inp: BriefingInputs, briefing_type: str) -> list[dict[str, Any]]:
    """Only from AVAILABLE categories (a count over partial data is not an
    organization count) and only non-zero (a zero has nothing to reference)."""
    metrics = []
    for key, label, category, select, severity in _HEADLINES[briefing_type]:
        if inp.availability[category] != AVAILABLE:
            continue
        facts = select(inp)
        if facts:
            metrics.append({
                "key": key, "label": label, "value": len(facts), "unit": "COUNT", "direction": "UNKNOWN",
                "severity": severity, "sourceRefs": [f.id for f in facts],
            })
    return metrics


# ---------------------------------------------------------------------------
# Draft
# ---------------------------------------------------------------------------


def _type_categories(briefing_type: str) -> list[str]:
    return list(dict.fromkeys(c for spec in SECTION_SPECS[briefing_type] for c in spec.categories))


def _overall_summary(inp: BriefingInputs, briefing_type: str, metrics: list[dict[str, Any]]) -> str:
    categories = _type_categories(briefing_type)
    sentences = [f"{m['label']}: {m['value']}." for m in metrics]
    if not sentences:
        core = [c for c in ("tasks", "meetings", "actionProposals") if inp.availability[c] == AVAILABLE]
        sentences.append("No headline counts are above zero in the supplied facts." if core else "Core task, meeting, and proposal data was not fully supplied.")
    partial = [c for c in categories if inp.availability[c] == PARTIAL]
    missing = [c for c in categories if inp.availability[c] == UNAVAILABLE]
    if partial:
        sentences.append(f"Partial data only: {_labels(partial)}.")
    if missing:
        sentences.append(f"Not supplied: {_labels(missing)}.")
    return " ".join(sentences)


def _confidence(sections: list[dict[str, Any]]) -> float:
    """Coverage-based: how much of the briefing rests on complete data."""
    weight = {AVAILABLE: 1.0, PARTIAL: 0.5, UNAVAILABLE: 0.0}
    coverage = sum(weight[s["availability"]] for s in sections) / len(sections)
    return round(0.4 + 0.5 * coverage, 2)


def build_draft(inp: BriefingInputs) -> dict[str, Any]:
    briefing_type = inp.request["briefingType"]
    sections = []
    for spec in SECTION_SPECS[briefing_type]:
        availability = section_availability(inp, spec.categories)
        items = spec.build(inp, spec.id) if availability != UNAVAILABLE else []
        sections.append({
            "id": spec.id, "title": spec.title, "kind": spec.kind, "availability": availability,
            "summary": _section_summary(inp, spec, availability, items), "items": items,
        })
    metrics = headline_metrics(inp, briefing_type)
    return {
        "jobId": inp.request["jobId"],
        "briefingType": briefing_type,
        "period": dict(inp.period),
        "summary": _overall_summary(inp, briefing_type, metrics),
        "trajectory": "UNKNOWN",
        "headlineMetrics": metrics,
        "sections": sections,
        "sourceRefs": [],
        "confidence": _confidence(sections),
    }


def attach_source_refs(response: dict[str, Any], inp: BriefingInputs) -> dict[str, Any]:
    used = [r for m in response["headlineMetrics"] for r in m["sourceRefs"]]
    used += [r for s in response["sections"] for i in s["items"] for r in i["sourceRefs"]]
    response["sourceRefs"] = [
        {"ref": ref, "sourceType": inp.by_id[ref].source_type, "sourceId": inp.by_id[ref].source_id, "capturedAt": inp.by_id[ref].captured_at}
        for ref in dict.fromkeys(used)
        if ref in inp.by_id
    ]
    return response


# ---------------------------------------------------------------------------
# Narrative (LLM) stage and its guards
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"(?<![A-Za-z])\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> set[str]:
    found = set()
    for token in _NUMBER_RE.findall(text):
        try:
            found.add(format(float(token.replace(",", "")), "g"))
        except ValueError:
            continue
    return found


def allowed_numbers(draft: dict[str, Any], inp: BriefingInputs) -> set[str]:
    supplied = json.dumps({c: [f.data for f in inp.facts[c]] for c in FACT_CATEGORIES}, ensure_ascii=False, default=str)
    return _numbers(json.dumps(draft, ensure_ascii=False, default=str)) | _numbers(supplied) | _numbers(json.dumps(inp.period))


def grounded_text(text: Any, allowed: set[str], limit: int) -> str | None:
    """Model prose is used only when every number in it already exists in the draft or
    the supplied facts and it claims nothing was executed."""
    if not isinstance(text, str) or not text.strip() or len(text) > limit:
        return None
    text = " ".join(text.split())
    if has_execution_claim(text) or not _numbers(text) <= allowed:
        return None
    return text


def narrative_tool_spec(section_ids: tuple[str, ...]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": NARRATIVE_TOOL_NAME,
            "description": "Submit the narrative for this executive briefing. Call exactly once.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "2-4 sentence executive summary grounded only in the draft and facts."},
                    "trajectory": {"type": "string", "enum": list(TRAJECTORIES)},
                    "trajectory_refs": {"type": "array", "items": {"type": "string"}, "description": "Fact ids that justify a non-UNKNOWN trajectory."},
                    "sections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"id": {"type": "string", "enum": list(section_ids)}, "summary": {"type": "string"}},
                            "required": ["id", "summary"],
                            "additionalProperties": False,
                        },
                    },
                    "recommendations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "section_id": {"type": "string", "enum": list(section_ids)},
                                "label": {"type": "string"},
                                "detail": {"type": "string"},
                                "severity": {"type": "string", "enum": list(SEVERITIES)},
                                "source_refs": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                            },
                            "required": ["section_id", "label", "source_refs"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["summary", "trajectory", "sections"],
                "additionalProperties": False,
            },
        },
    }


NARRATIVE_SYSTEM_PROMPT = f"""You write the narrative for a CEO's executive briefing. You receive a grounded
draft (sections, items, metrics) and the authorized facts it was built from.

RULES
- Use only the draft and the facts. Never invent a metric, amount, percentage, customer,
  vendor, deadline, completed action, or proposal id.
- Every number you write must already appear in the draft or the facts.
- UNAVAILABLE means unknown: never call it zero, good, or bad. AVAILABLE with no items is a
  real zero. PARTIAL data covers only the listed records: never generalize it to the whole
  organization or to all customers.
- A single call's sentiment, health score, or risk is about that call only.
- Agent catalog ACTIVE status is not uptime, health, or activity.
- Platform subscription billing is never the customer's revenue.
- Nothing has been approved or executed unless a fact says so. Do not say anything was
  created, scheduled, sent, or approved by you.
- recommendations are optional advice; each must cite the fact ids (source_refs) that
  support it and belong to the named section. They never execute anything.
- trajectory is UNKNOWN unless trajectory_refs cite facts showing a direction.
- Write section summaries only for sections that are not UNAVAILABLE.

Call `{NARRATIVE_TOOL_NAME}` exactly once."""


def _prompt_payload(draft: dict[str, Any], inp: BriefingInputs) -> str:
    facts = {
        category: {
            "availability": inp.availability[category],
            "items": [{"id": f.id, "sourceType": f.source_type, "capturedAt": f.captured_at, "data": f.data} for f in inp.facts[category]],
        }
        for category in _type_categories(draft["briefingType"])
    }
    payload = {
        "briefingType": draft["briefingType"],
        "period": draft["period"],
        "organization": inp.request.get("organization") or {},
        "language": (inp.request.get("requester") or {}).get("language") or "en",
        "draft": {k: draft[k] for k in ("summary", "headlineMetrics", "sections")},
        "facts": facts,
    }
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return text if len(text) <= _MAX_PROMPT_CHARS else text[:_MAX_PROMPT_CHARS] + "\n[... truncated for length ...]"


def _valid_refs(refs: Any, inp: BriefingInputs, categories: tuple[str, ...]) -> list[str] | None:
    if not isinstance(refs, list) or not refs:
        return None
    cleaned = [r for r in refs if isinstance(r, str)]
    if len(cleaned) != len(refs) or any(r not in inp.by_id or inp.by_id[r].category not in categories for r in cleaned):
        return None
    return list(dict.fromkeys(cleaned))


def apply_narrative(draft: dict[str, Any], args: dict[str, Any], inp: BriefingInputs) -> tuple[dict[str, Any], int]:
    """Merge checked model output into the draft. Returns the briefing and how many
    model contributions were rejected."""
    allowed = allowed_numbers(draft, inp)
    rejected = 0
    specs = {spec.id: spec for spec in SECTION_SPECS[draft["briefingType"]]}
    sections = {s["id"]: s for s in draft["sections"]}

    if (summary := grounded_text(args.get("summary"), allowed, 4_000)) is not None:
        draft["summary"] = summary
    elif args.get("summary"):
        rejected += 1

    trajectory = args.get("trajectory")
    if trajectory in TRAJECTORIES and trajectory != "UNKNOWN":
        if _valid_refs(args.get("trajectory_refs"), inp, FACT_CATEGORIES):
            draft["trajectory"] = trajectory
        else:
            rejected += 1

    for raw in args.get("sections") or []:
        section = sections.get(raw.get("id")) if isinstance(raw, dict) else None
        if section is None or section["availability"] == UNAVAILABLE:
            rejected += 1
            continue
        text = grounded_text(raw.get("summary"), allowed, 3_000)
        if text is None:
            rejected += 1
            continue
        if section["availability"] == PARTIAL and (caveat := partial_caveat(inp, specs[section["id"]])) and caveat not in text:
            text = f"{text} {caveat}"
        if note := specs[section["id"]].note.strip():
            text = text if note in text else f"{text} {note}"
        section["summary"] = text[:4_000]

    added: dict[str, int] = {}
    for raw in args.get("recommendations") or []:
        section = sections.get(raw.get("section_id")) if isinstance(raw, dict) else None
        spec = specs.get(section["id"]) if section else None
        refs = _valid_refs(raw.get("source_refs"), inp, spec.categories) if spec else None
        label = grounded_text(raw.get("label"), allowed, 300) if spec else None
        detail = grounded_text(raw.get("detail"), allowed, 2_000) if spec and raw.get("detail") else None
        if (
            section is None or section["availability"] == UNAVAILABLE or refs is None or label is None
            or (raw.get("detail") and detail is None)
            or added.get(section["id"], 0) >= _MAX_RECOMMENDATIONS_PER_SECTION or len(section["items"]) >= 50
        ):
            rejected += 1
            continue
        key = "rec-" + hashlib.sha256((label + "|" + "|".join(refs)).encode()).hexdigest()[:12]
        section["items"].append(_item(section["id"], key, label, refs=refs, detail=detail, severity=raw.get("severity") if raw.get("severity") in SEVERITIES else None))
        added[section["id"]] = added.get(section["id"], 0) + 1
    return draft, rejected


async def write_narrative(draft: dict[str, Any], inp: BriefingInputs, llm_client: LLMClient) -> dict[str, Any]:
    section_ids = REQUIRED_SECTION_IDS[draft["briefingType"]]
    try:
        turn = await llm_client.complete(
            system=NARRATIVE_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": _prompt_payload(draft, inp)}],
            tools=[narrative_tool_spec(section_ids)],
            force_tool=NARRATIVE_TOOL_NAME,
        )
    except RuntimeError as exc:
        raise BriefingModelError(str(exc)) from exc
    if not turn.tool_calls or not isinstance(turn.tool_calls[0].arguments, dict):
        raise BriefingModelError("The model did not return a structured briefing narrative.")
    draft, rejected = apply_narrative(draft, turn.tool_calls[0].arguments, inp)
    if rejected:
        logger.info("Briefing %s: rejected %d ungrounded model contribution(s).", draft["jobId"], rejected)
    return draft


# ---------------------------------------------------------------------------
# Contract check and entry point
# ---------------------------------------------------------------------------


def validate_briefing(response: dict[str, Any], inp: BriefingInputs) -> list[str]:
    """Grounding rules of contract §6 checked against the request. Returns every
    violation (empty = valid)."""
    errors: list[str] = []
    briefing_type = inp.request["briefingType"]
    specs = SECTION_SPECS[briefing_type]
    if response.get("period") != inp.period:
        errors.append("period must echo the supplied period exactly")
    if response.get("jobId") != inp.request["jobId"]:
        errors.append("jobId must echo the request")
    ids = [s.get("id") for s in response.get("sections") or []]
    if ids != list(REQUIRED_SECTION_IDS[briefing_type]):
        errors.append(f"sections must be exactly {list(REQUIRED_SECTION_IDS[briefing_type])} in order, got {ids}")
        return errors
    used: list[str] = []
    for spec, section in zip(specs, response["sections"]):
        expected = section_availability(inp, spec.categories)
        if section.get("availability") != expected:
            errors.append(f"{spec.id}: availability {section.get('availability')} does not match the supplied facts ({expected})")
        if section.get("availability") == UNAVAILABLE and section.get("items"):
            errors.append(f"{spec.id}: an UNAVAILABLE section cannot contain items")
        for item in section.get("items") or []:
            refs = item.get("sourceRefs") or []
            used += refs
            if not refs:
                errors.append(f"{spec.id}/{item.get('id')}: every item needs at least one sourceRef")
            for ref in refs:
                if ref not in inp.by_id:
                    errors.append(f"{spec.id}/{item.get('id')}: sourceRef {ref!r} is not a supplied fact")
                elif inp.by_id[ref].category not in spec.categories:
                    errors.append(f"{spec.id}/{item.get('id')}: sourceRef {ref!r} is outside this section's fact categories")
            if item.get("recommendationOnly") is False:
                if spec.kind != "DECISION_CARDS":
                    errors.append(f"{spec.id}/{item.get('id')}: executable items belong only in decision-card sections")
                if item.get("proposalId") not in inp.proposal_ids:
                    errors.append(f"{spec.id}/{item.get('id')}: proposalId {item.get('proposalId')!r} is not a supplied Main Backend proposal")
                if item.get("proposalAction") not in {"APPROVE", "REJECT", "RETRY"}:
                    errors.append(f"{spec.id}/{item.get('id')}: executable items need a proposalAction")
            elif item.get("proposalAction") is not None:
                errors.append(f"{spec.id}/{item.get('id')}: a recommendation-only item cannot carry a proposalAction")
            elif item.get("proposalId") is not None and item["proposalId"] not in inp.proposal_ids:
                errors.append(f"{spec.id}/{item.get('id')}: proposalId {item['proposalId']!r} is not a supplied Main Backend proposal")
    for metric in response.get("headlineMetrics") or []:
        refs = metric.get("sourceRefs") or []
        used += refs
        if not refs or any(r not in inp.by_id for r in refs):
            errors.append(f"headline metric {metric.get('key')}: every sourceRef must be a supplied fact")
    listed = {r.get("ref"): r for r in response.get("sourceRefs") or []}
    for ref in dict.fromkeys(used):
        entry, fact = listed.get(ref), inp.by_id.get(ref)
        if fact is not None and (entry is None or (entry.get("sourceType"), entry.get("sourceId"), entry.get("capturedAt")) != (fact.source_type, fact.source_id, fact.captured_at)):
            errors.append(f"sourceRefs must list {ref!r} with its supplied sourceType, sourceId, and capturedAt")
    for ref in listed:
        if ref not in inp.by_id:
            errors.append(f"sourceRefs lists {ref!r}, which is not a supplied fact")
    return errors


async def generate_briefing(request: dict[str, Any], llm_client: LLMClient | None, *, use_llm: bool = True) -> dict[str, Any]:
    """`request` is the validated request body (camelCase). Returns the raw response."""
    inp = BriefingInputs(request)
    briefing = build_draft(inp)
    if use_llm and llm_client is not None:
        briefing = await write_narrative(briefing, inp, llm_client)
    briefing = attach_source_refs(briefing, inp)
    if errors := validate_briefing(briefing, inp):
        raise BriefingContractError("; ".join(errors))
    return briefing
