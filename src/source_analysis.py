"""Analyzer behind `POST /api/v1/ai/jobs/analyze-source` (integration contract §6-§7).

The model identifies *what* was asked for; this module decides what is safe to
send. In particular:

- four action kinds are proposed: CREATE_TASK, SCHEDULE_MEETING, UPDATE_CONTACT
  (lead status / call note on a Noltra customer) and CREATE_SUPPORT_TICKET;
- a customer id only ever comes from the KNOWN CUSTOMERS Main Backend matched to
  the source (caller phone, meeting speakers) - never from the model's guess;
- the model reports dates as local pieces (date, time, stated timezone) and the
  UTC instant is computed here, deterministically;
- a date without a time, a missing platform, or a named invitee without an email
  becomes a clarification question - never a midnight default or a display name;
- every payload goes through the §7 whitelist before it leaves this service.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .action_payloads import (
    CREATE_SUPPORT_TICKET,
    CREATE_TASK,
    LEAD_STATUSES,
    SCHEDULE_MEETING,
    TICKET_PRIORITIES,
    UPDATE_CONTACT,
    DEPARTMENTS,
    PRIORITIES,
    is_object_id,
    sanitize_contact_update_payload,
    sanitize_ticket_payload,
    clean_local_date,
    clean_local_time,
    human_date,
    human_time,
    is_email,
    is_valid_timezone,
    normalize_emails,
    normalize_platform,
    parse_instant,
    sanitize_meeting_payload,
    sanitize_task_payload,
    split_invitees,
)
from .agent_catalog import AGENT_TYPES, AgentCatalogStore
from .llm import LLMClient
from .reply_format import structured_summary
from .timeutils import resolve_to_utc_iso8601

ANALYSIS_TOOL_NAME = "submit_source_analysis"

_SOURCE_PLATFORM = {"GOOGLE_MEET": "GOOGLE_MEET", "ZOOM_MEETING": "ZOOM"}
_RISK_LEVELS = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_SEGMENT_CATEGORIES = ("OBJECTION", "COMMITMENT", "ACTION_ITEM")
_PATTERN_KEYS = {
    "value_proposition": "valueProposition",
    "pricing_objection": "pricingObjection",
    "budget_approval": "budgetApproval",
    "market_trends": "marketTrends",
    "follow_up_requests": "followUpRequests",
}
# Never forwarded to the model: short-lived download URLs and anything credential-like.
_PRIVATE_KEYS = {"downloadUrl", "url", "signedUrl", "audioUrl", "recordingUrl", "mediaUrl", "audio", "credentials", "tokens", "accessToken", "refreshToken", "apiKey"}
_MAX_SOURCE_CHARS = 120_000
_MAX_ATTACHMENT_CHARS = 8_000
_MAX_ACTIONS = 20
_MAX_QUESTIONS = 10
_DEFAULT_MEETING_MINUTES = 30

_MONTH_NUMBER = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_MONTH_DATE_RE = re.compile(
    r"\b(?:" + "|".join(_MONTH_NUMBER) + r")\s+(\d{1,2})(?:st|nd|rd|th)?\b|\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:" + "|".join(_MONTH_NUMBER) + r")\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(r"\b(\d{1,2})(?:\s*:\s*(\d{2}))?\s*([ap])\.?m\.?\b", re.IGNORECASE)


@dataclass
class _JobFacts:
    organization_id: str
    source_type: str
    effective_timezone: str | None
    reference: datetime | None
    default_platform: str | None
    participant_emails: dict[str, str] = field(default_factory=dict)
    # Noltra customers Main Backend matched to this source: id -> summary.
    customers: dict[str, dict[str, Any]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Source text
# ---------------------------------------------------------------------------


def _clean_lines(text: str) -> str:
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def _segments_text(segments: Any) -> str:
    lines = []
    for segment in segments if isinstance(segments, list) else []:
        if not isinstance(segment, dict):
            continue
        words = segment.get("text")
        if not isinstance(words, str) and isinstance(segment.get("words"), list):
            words = " ".join(str(w.get("text", "")) for w in segment["words"] if isinstance(w, dict))
        if isinstance(words, str) and words.strip():
            participant = segment.get("participant") if isinstance(segment.get("participant"), dict) else {}
            speaker = segment.get("speaker") or participant.get("name")
            lines.append(f"{speaker}: {words.strip()}" if speaker else words.strip())
    return "\n".join(lines)


def _attachment_text(attachment: dict[str, Any]) -> str:
    name = attachment.get("fileName") or attachment.get("originalName") or attachment.get("name") or "attachment"
    pieces = [
        attachment[key].strip()
        for key in ("extractedText", "text", "transcription", "transcript", "content")
        if isinstance(attachment.get(key), str) and attachment[key].strip()
    ]
    body = "\n".join(pieces)[:_MAX_ATTACHMENT_CHARS]
    return f"- {name} ({attachment.get('mimeType') or attachment.get('type') or 'unknown type'}):\n{body}" if body else ""


def _message_source_text(context: dict[str, Any]) -> tuple[str, bool]:
    """USER_MESSAGE: the latest message is what gets analyzed; history, attachments
    and existing proposals are there to resolve references and avoid duplicates."""
    message = context.get("message") if isinstance(context.get("message"), dict) else {}
    conversation = context.get("conversation") if isinstance(context.get("conversation"), dict) else {}
    latest = _clean_lines(message.get("content")) if isinstance(message.get("content"), str) else ""
    attachments = [_attachment_text(a) for a in context.get("attachments") or [] if isinstance(a, dict)]
    attachments = [a for a in attachments if a]

    history = [h for h in conversation.get("history") or [] if isinstance(h, dict) and str(h.get("id")) != str(message.get("id"))]
    if all(isinstance(h.get("createdAt"), str) for h in history):
        history.sort(key=lambda h: h["createdAt"])
    history_lines = [
        f"[{h.get('createdAt', '?')}] {h.get('senderType', 'UNKNOWN')} (processingStatus={h.get('processingStatus', 'n/a')}): {_clean_lines(h['content'])}"
        for h in history[-20:]
        if isinstance(h.get("content"), str) and h["content"].strip()
    ]
    proposals = [
        {
            "proposalId": p.get("proposalId") or p.get("id"),
            "actionType": p.get("actionType"),
            "status": p.get("status"),
            "title": (p.get("payload") or {}).get("title") if isinstance(p.get("payload"), dict) else None,
            "openQuestions": [q.get("question") for q in p.get("clarificationQuestions") or [] if isinstance(q, dict)],
        }
        for p in context.get("pendingProposals") or []
        if isinstance(p, dict)
    ]

    blocks = []
    if history_lines:
        blocks.append("CONVERSATION HISTORY (oldest first):\n" + "\n".join(history_lines))
    blocks.append("LATEST USER MESSAGE (analyze this):\n" + (latest or "(no text)"))
    if attachments:
        blocks.append("ATTACHMENTS ON THE LATEST MESSAGE:\n" + "\n".join(attachments))
    if proposals:
        blocks.append("EXISTING PROPOSALS IN THIS CONVERSATION (never propose these again):\n" + json.dumps(proposals, ensure_ascii=False, default=str))
    return "\n\n".join(blocks), bool(latest or attachments)


def build_source_text(source_type: str, context: dict[str, Any]) -> tuple[str, bool]:
    """Returns the text to analyze and whether it has any analyzable content."""
    if source_type == "USER_MESSAGE":
        text, has_content = _message_source_text(context)
    else:
        transcript = context.get("transcript") if isinstance(context.get("transcript"), dict) else {}
        text = _clean_lines(transcript["text"]) if isinstance(transcript.get("text"), str) else ""
        text = text or _segments_text(transcript.get("segments"))
        has_content = bool(text)
    if len(text) > _MAX_SOURCE_CHARS:
        half = _MAX_SOURCE_CHARS // 2
        text = f"{text[:half]}\n[... middle of source omitted for length ...]\n{text[-half:]}"
    return text, has_content


def _strip_private(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_private(v) for k, v in value.items() if k not in _PRIVATE_KEYS}
    if isinstance(value, list):
        return [_strip_private(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# Prompt and tool schema
# ---------------------------------------------------------------------------


def _local_moment_schema(what: str) -> dict[str, Any]:
    return {
        "type": "object",
        "description": f"The {what} exactly as stated in the source, as local pieces. Never compute UTC yourself.",
        "properties": {
            "local_date": {"type": "string", "description": "YYYY-MM-DD, only if a date was stated or is unambiguously implied (e.g. 'tomorrow' from the reference date)."},
            "local_time": {"type": "string", "description": "24-hour HH:MM, ONLY if a clock time was actually stated. Omit when only a date is known - never default to midnight."},
            "timezone": {"type": "string", "description": "IANA name (e.g. 'Asia/Dhaka'), ONLY if the source explicitly names a timezone/city for this time. Omit otherwise."},
        },
        "additionalProperties": False,
    }


def build_analysis_tool_spec() -> dict[str, Any]:
    score = {"type": "number", "minimum": 0, "maximum": 100}
    return {
        "type": "function",
        "function": {
            "name": ANALYSIS_TOOL_NAME,
            "description": "Submit the complete analysis of this source. Call exactly once.",
            "parameters": {
                "type": "object",
                "properties": {
                    "actions": {
                        "type": "array",
                        "description": "Distinct follow-up actions: tasks, meetings, CRM updates for a known customer, and support tickets. Empty when none.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "enum": [CREATE_TASK, SCHEDULE_MEETING, UPDATE_CONTACT, CREATE_SUPPORT_TICKET]},
                                "customer_id": {"type": "string", "description": "The id of the customer this action is about, copied from KNOWN CUSTOMERS. Omit when the customer is not in that list."},
                                "lead_status": {"type": "string", "enum": list(LEAD_STATUSES), "description": "UPDATE_CONTACT only: the customer's new lead status, only when the conversation clearly moved it."},
                                "ticket_priority": {"type": "string", "enum": list(TICKET_PRIORITIES), "description": "CREATE_SUPPORT_TICKET only."},
                                "ticket_category": {"type": "string", "description": "CREATE_SUPPORT_TICKET only: a short category such as Billing, Technical, Delivery, Account."},
                                "agent_type": {"type": "string", "enum": sorted(AGENT_TYPES), "description": "The business domain best suited to own this action."},
                                "title": {"type": "string", "description": "Short actionable title, max 200 characters. For CREATE_SUPPORT_TICKET this is the ticket subject; for UPDATE_CONTACT a short label such as 'Update Acme after call'."},
                                "details": {"type": "string", "description": "Task description, meeting agenda, the CRM note to log (UPDATE_CONTACT), or the problem description (CREATE_SUPPORT_TICKET). Only what the source supports."},
                                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                                "evidence": {"type": "array", "items": {"type": "string"}, "description": "Verbatim quotes from the source that justify this action."},
                                "priority": {"type": "string", "enum": sorted(PRIORITIES), "description": "CREATE_TASK only."},
                                "department": {"type": "string", "enum": sorted(DEPARTMENTS), "description": "CREATE_TASK only, when clear."},
                                "tags": {"type": "array", "items": {"type": "string"}, "description": "CREATE_TASK only: a few short lowercase tags."},
                                "subtasks": {"type": "array", "items": {"type": "string"}, "description": "CREATE_TASK only: concrete steps that were stated."},
                                "estimated_duration_minutes": {"type": "integer", "minimum": 0},
                                "due": _local_moment_schema("CREATE_TASK due date"),
                                "platform": {"type": "string", "enum": ["ZOOM", "GOOGLE_MEET"], "description": "SCHEDULE_MEETING only, and only if the platform was stated."},
                                "start": _local_moment_schema("SCHEDULE_MEETING start"),
                                "duration_minutes": {"type": "integer", "minimum": 1, "maximum": 1440, "description": "SCHEDULE_MEETING only, if stated."},
                                "invitee_emails": {"type": "array", "items": {"type": "string"}, "description": "SCHEDULE_MEETING only: email addresses literally present in the source."},
                                "invitees_without_email": {"type": "array", "items": {"type": "string"}, "description": "SCHEDULE_MEETING only: names of people to invite whose email address is not in the source."},
                                "reminder_minutes_before_start": {"type": "integer", "minimum": 0},
                            },
                            "required": ["action_type", "agent_type", "title", "confidence"],
                            "additionalProperties": False,
                        },
                    },
                    "text_summary": {
                        "type": "string",
                        "description": "A short plain-prose overview of the call/meeting: 2 to 4 sentences, no bullets.",
                    },
                    "summary_points": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": (
                            "Organized bullet points under the text summary: important information first, then "
                            "decisions, customer requests, and next steps. One short, self-contained sentence each."
                        ),
                    },
                    "overall_confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "sentiment": {
                        "type": "object",
                        "properties": {"positive": score, "neutral": score, "negative": score},
                        "required": ["positive", "neutral", "negative"],
                        "additionalProperties": False,
                    },
                    "customer_health_score": score,
                    "customer_risk_level": {"type": "string", "enum": list(_RISK_LEVELS)},
                    "pattern_detection": {
                        "type": "object",
                        "description": "Omit a signal you could not meaningfully evaluate. 0 means evaluated and absent.",
                        "properties": {key: score for key in _PATTERN_KEYS},
                        "additionalProperties": False,
                    },
                    "classified_segments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "category": {"type": "string", "enum": list(_SEGMENT_CATEGORIES)},
                                "text": {"type": "string"},
                                "speaker": {"type": "string"},
                                "start_time_seconds": {"type": "number", "minimum": 0},
                                "end_time_seconds": {"type": "number", "minimum": 0},
                                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            },
                            "required": ["category", "text"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["actions", "text_summary", "summary_points", "sentiment", "customer_health_score", "customer_risk_level", "pattern_detection"],
                "additionalProperties": False,
            },
        },
    }


def build_analysis_system_prompt(source_type: str) -> str:
    kind = "a chat message sent to the business's AI Chief of Staff" if source_type == "USER_MESSAGE" else "a meeting or phone call transcript"
    message_rules = """
CHAT MESSAGE RULES
- Propose actions requested in the LATEST USER MESSAGE. Earlier user messages whose
  processingStatus shows they were never processed may also be included.
- Never propose an action that duplicates an EXISTING PROPOSAL.
- If the latest message only answers an existing proposal's open question, propose nothing.
""" if source_type == "USER_MESSAGE" else ""
    return f"""You are the analysis engine of a small business's AI Chief of Staff. You are reading
{kind}. You never execute anything: every action you return is only a proposal
that a human must approve.

ACTIONS - exactly four kinds exist
- CREATE_TASK: a concrete to-do someone must do ("send the quotation", "prepare the report").
- SCHEDULE_MEETING: a meeting that should be scheduled.
- UPDATE_CONTACT: keep the customer's record in Noltra's CRM current after this
  conversation. Only for a customer in KNOWN CUSTOMERS (copy its id into customer_id).
  `details` is the note to log on the customer (what was discussed, agreed, asked for and
  promised, with figures and dates - 2 to 6 sentences); set `lead_status` only when the
  conversation clearly moved the relationship (e.g. a proposal was requested -> PROPOSAL,
  terms being negotiated -> NEGOTIATION, the customer said yes -> CLOSED_WON, they
  declined -> CLOSED_LOST). Propose at most one UPDATE_CONTACT per customer, and only when
  the conversation contains something worth recording.
- CREATE_SUPPORT_TICKET: a customer reported a problem, complaint, defect, billing error
  or service issue that someone must resolve. `title` is the ticket subject, `details`
  the problem as the customer described it (what, since when, impact, what they want),
  plus ticket_priority (URGENT only for an outage, a blocked customer or a stated legal /
  financial risk) and ticket_category. Set customer_id when the customer is in KNOWN
  CUSTOMERS. A follow-up the business owes is a CREATE_TASK, not a ticket.
- Sending an email or similar: if it is a concrete to-do, return it as a CREATE_TASK;
  otherwise mention it only in the summary. Never invent other action kinds.
- customer_id on any action: only an id from KNOWN CUSTOMERS, when the action is about
  that customer. Never invent or alter an id.
- One action per distinct request. Return an empty list when nothing actionable was asked.
- Never assign a person or invent user ids.
{message_rules}
DATES AND TIMES
- Report dates and times as local pieces only (local_date, local_time, timezone). The
  service computes the exact instant; do not compute UTC or offsets.
- Resolve relative dates ("tomorrow", "next Monday") from the reference local date given
  in the user message.
- local_time only when a clock time was actually stated. Date-only means no local_time.
- timezone only when the source names one for that time; convert a city name to its IANA
  name ("Dhaka" -> "Asia/Dhaka"). Otherwise omit it.

INVITEES
- invitee_emails: only email addresses literally present in the source.
- invitees_without_email: names of people to invite whose address is unknown.

ANALYSIS
- sentiment: positive/neutral/negative percentages summing to 100.
- customer_health_score 0-100 (higher is healthier) and customer_risk_level.
- pattern_detection: 0-100 per signal; omit a signal you cannot judge.
- classified_segments: verbatim excerpts tagged OBJECTION, COMMITMENT, or ACTION_ITEM.
- text_summary: a short overview of what the call/meeting was about, in plain prose -
  2 to 4 sentences, no bullets, not a transcript recap.
- summary_points: organized bullet points that sit under text_summary. Group them in
  this order: important information (key facts, figures, concerns), then decisions
  made, then customer requests, then next steps (who does what, by when - including
  narrative-only follow-ups). Skip a group the source has nothing for. Usually 3 to 8
  points, fewer for a short call, more for a long meeting. Each point is one
  self-contained sentence with names and specifics, no leading dash, number or label.
- Base everything strictly on the source.

Call `{ANALYSIS_TOOL_NAME}` exactly once."""


def _reference_line(facts: _JobFacts) -> str:
    if facts.reference is None:
        return "Reference time: unknown - omit any relative date you cannot resolve."
    if facts.effective_timezone:
        local = facts.reference.astimezone(ZoneInfo(facts.effective_timezone))
        return (
            f"Reference time: {facts.reference.isoformat()}. In the effective timezone "
            f"{facts.effective_timezone} that is {local:%A}, {human_date(local.date().isoformat())} "
            f"(local date {local.date().isoformat()}, local time {local:%H:%M})."
        )
    return f"Reference time: {facts.reference.isoformat()}. No effective timezone is known - never guess one."


def _user_message(job: dict[str, Any], facts: _JobFacts, text: str) -> str:
    context = job.get("context") or {}
    header = [f"Source type: {facts.source_type}", _reference_line(facts)]
    if facts.effective_timezone:
        header.append(f"Effective timezone: {facts.effective_timezone}")
    meeting = context.get("meeting") if isinstance(context.get("meeting"), dict) else {}
    names = [_participant_name(p) for p in meeting.get("participants") or []]
    if names := [n for n in names if n]:
        header.append(f"Participants: {', '.join(names)}")
    for key in ("organization", "requester"):
        if isinstance(context.get(key), dict):
            header.append(f"{key.capitalize()}: {json.dumps(_strip_private(context[key]), ensure_ascii=False, default=str)[:2_000]}")
    if facts.customers:
        header.append("KNOWN CUSTOMERS (Noltra CRM records matched to this source; the only valid customer_id values):\n" + json.dumps(list(facts.customers.values()), ensure_ascii=False))
    else:
        header.append("KNOWN CUSTOMERS: none matched - do not propose UPDATE_CONTACT and omit customer_id.")
    return "\n".join(header) + f"\n\nSOURCE:\n{text}"


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _participant_name(participant: Any) -> str | None:
    if isinstance(participant, str):
        return participant.strip() or None
    if isinstance(participant, dict) and isinstance(participant.get("name"), str):
        return participant["name"].strip() or None
    return None


def _job_facts(job: dict[str, Any]) -> _JobFacts:
    context = job.get("context") or {}
    organization = context.get("organization") if isinstance(context.get("organization"), dict) else {}
    requester = context.get("requester") if isinstance(context.get("requester"), dict) else {}
    # Main Backend already resolves effectiveTimezone (requester, then organization);
    # the fallbacks only cover an older request shape. Never a hard-coded zone.
    timezone = next(
        (tz for tz in (context.get("effectiveTimezone"), requester.get("timezone"), organization.get("timezone")) if is_valid_timezone(tz)),
        None,
    )
    meeting = context.get("meeting") if isinstance(context.get("meeting"), dict) else {}
    participant_emails = {
        p["name"].strip().lower(): p["email"].strip().lower()
        for p in meeting.get("participants") or []
        if isinstance(p, dict) and isinstance(p.get("name"), str) and is_email(p.get("email"))
    }
    customers: dict[str, dict[str, Any]] = {}
    for raw in context.get("customers") if isinstance(context.get("customers"), list) else []:
        if isinstance(raw, dict) and is_object_id(raw.get("id")) and isinstance(raw.get("name"), str):
            summary = {k: raw[k] for k in ("id", "name", "company", "email", "leadStatus") if isinstance(raw.get(k), str) and raw[k].strip()}
            customers[raw["id"].strip()] = summary
        if len(customers) == 10:
            break
    source_type = job["source"]["type"]
    return _JobFacts(
        organization_id=job["organizationId"],
        source_type=source_type,
        effective_timezone=timezone,
        reference=parse_instant(context.get("occurredAt")) or parse_instant(job.get("generatedAt")),
        default_platform=_SOURCE_PLATFORM.get(source_type) or normalize_platform(meeting.get("platform")),
        participant_emails=participant_emails,
        customers=customers,
    )


def _question(qid: str, field_name: str, question: str, input_type: str) -> dict[str, Any]:
    return {"id": qid[:128], "field": field_name, "question": question[:2_000], "inputType": input_type, "required": True}


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:60]


def _moment(raw: Any) -> tuple[str | None, str | None, str | None]:
    raw = raw if isinstance(raw, dict) else {}
    tz = raw.get("timezone").strip() if isinstance(raw.get("timezone"), str) else None
    return clean_local_date(raw.get("local_date")), clean_local_time(raw.get("local_time")), tz if is_valid_timezone(tz) else None


def _task_action(raw: dict[str, Any], facts: _JobFacts) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    questions: list[dict[str, Any]] = []
    payload = sanitize_task_payload(
        {
            "title": raw.get("title"),
            "description": raw.get("details"),
            "priority": raw.get("priority") or "MEDIUM",
            "department": raw.get("department"),
            "tags": [t.lower() for t in raw.get("tags") or [] if isinstance(t, str)],
            "subtasks": raw.get("subtasks"),
            "estimatedDurationMinutes": raw.get("estimated_duration_minutes"),
        }
    )
    local_date, local_time, stated_tz = _moment(raw.get("due"))
    if local_date:
        timezone = stated_tz or facts.effective_timezone
        if timezone:
            # "Due tomorrow" means by the end of that local day when no time was given.
            if due_date := resolve_to_utc_iso8601(local_date, local_time or "23:59:59", timezone):
                payload["dueDate"] = due_date
        else:
            questions.append(_question("task-due-date", "dueDate", f"Which timezone applies to the {human_date(local_date)} due date? Please answer with the date, time, and timezone.", "datetime"))
    return payload, questions


def _meeting_action(raw: dict[str, Any], facts: _JobFacts) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    questions: list[dict[str, Any]] = []
    platform = normalize_platform(raw.get("platform")) or facts.default_platform
    local_date, local_time, stated_tz = _moment(raw.get("start"))
    timezone = stated_tz or facts.effective_timezone
    payload: dict[str, Any] = {
        "platform": platform,
        "title": raw.get("title"),
        "agenda": raw.get("details"),
        "timezone": timezone,
        "durationMinutes": raw.get("duration_minutes") or _DEFAULT_MEETING_MINUTES,
        "reminderMinutesBeforeStart": raw.get("reminder_minutes_before_start"),
        "sendBot": True,
    }
    if not platform:
        questions.append(_question("meeting-platform", "platform", "Should this meeting be held on Zoom or Google Meet?", "choice"))

    if local_date and local_time and timezone:
        starts_at = resolve_to_utc_iso8601(local_date, local_time, timezone)
        if starts_at and (facts.reference is None or parse_instant(starts_at) > facts.reference):
            payload["startsAt"] = starts_at
        else:
            questions.append(_question("meeting-start-time", "startsAt", f"The mentioned start ({human_date(local_date)} at {human_time(local_time)} {timezone}) is not in the future. When should the meeting start?", "datetime"))
    elif local_date and local_time:
        questions.append(_question("meeting-start-time", "startsAt", f"Which timezone applies to the meeting on {human_date(local_date)} at {human_time(local_time)}? Please answer with the date, time, and timezone.", "datetime"))
    elif local_date:
        questions.append(_question("meeting-start-time", "startsAt", f"What time on {human_date(local_date)} should the meeting start?", "datetime"))
    else:
        questions.append(_question("meeting-start-time", "startsAt", "What date and time should the meeting start?", "datetime"))

    emails, names = split_invitees([*(raw.get("invitee_emails") or []), *(raw.get("invitees_without_email") or [])])
    used_ids: set[str] = set()
    for index, name in enumerate(dict.fromkeys(names), start=1):
        known = facts.participant_emails.get(name.lower())
        if known:
            emails.append(known)
            continue
        qid = f"invitee-email-{_slug(name) or index}"
        if qid in used_ids:
            continue
        used_ids.add(qid)
        questions.append(_question(qid, "invitees", f"What email address should be used to invite {name}?", "email"))
    payload["invitees"] = normalize_emails(emails)
    return sanitize_meeting_payload(payload), questions


def _evidence(raw: Any) -> list[dict[str, str]]:
    quotes = [q.strip()[:5_000] for q in raw if isinstance(q, str) and q.strip()] if isinstance(raw, list) else []
    return [{"text": quote} for quote in dict.fromkeys(quotes)][:10]


def _confidence(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, number)) if number == number else default


def _known_customer(raw: dict[str, Any], facts: _JobFacts) -> str | None:
    """`customer_id` only when it is one of the customers Main Backend matched."""
    value = raw.get("customer_id")
    return value.strip() if isinstance(value, str) and value.strip() in facts.customers else None


def _contact_update_action(raw: dict[str, Any], facts: _JobFacts) -> dict[str, Any] | None:
    customer_id = _known_customer(raw, facts)
    if customer_id is None:
        return None
    payload = sanitize_contact_update_payload({"customerId": customer_id, "leadStatus": raw.get("lead_status"), "note": raw.get("details")})
    if payload.get("leadStatus") and payload["leadStatus"] == facts.customers[customer_id].get("leadStatus"):
        del payload["leadStatus"]  # already the customer's status: nothing to change
    if not payload.get("leadStatus") and not payload.get("note"):
        return None
    return payload


def _ticket_action(raw: dict[str, Any], facts: _JobFacts) -> dict[str, Any] | None:
    payload = sanitize_ticket_payload(
        {
            "subject": raw.get("title"),
            "description": raw.get("details") or raw.get("title"),
            "category": raw.get("ticket_category"),
            "priority": raw.get("ticket_priority") or "MEDIUM",
            "customerId": _known_customer(raw, facts),
        }
    )
    return payload if payload.get("subject") and payload.get("description") else None


_ACTION_KIND = {CREATE_TASK: "task", SCHEDULE_MEETING: "meeting", UPDATE_CONTACT: "crm-update", CREATE_SUPPORT_TICKET: "ticket"}


def build_actions(args: dict[str, Any], facts: _JobFacts, catalog: AgentCatalogStore) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    counters = {action_type: 0 for action_type in _ACTION_KIND}
    seen: set[tuple[str, str]] = set()
    for raw in (args.get("actions") or [])[:_MAX_ACTIONS]:
        if not isinstance(raw, dict) or raw.get("action_type") not in counters:
            continue
        action_type = raw["action_type"]
        questions: list[dict[str, Any]] = []
        if action_type == SCHEDULE_MEETING:
            payload, questions = _meeting_action(raw, facts)
            label = payload.get("title")
        elif action_type == UPDATE_CONTACT:
            payload = _contact_update_action(raw, facts) or {}
            label = payload.get("customerId")  # one CRM update per customer
        elif action_type == CREATE_SUPPORT_TICKET:
            payload = _ticket_action(raw, facts) or {}
            label = payload.get("subject")
        else:
            payload, questions = _task_action(raw, facts)
            label = payload.get("title")
        if not label:
            continue
        if action_type in (CREATE_TASK, SCHEDULE_MEETING) and (customer_id := _known_customer(raw, facts)):
            payload["customerId"] = customer_id
        identity = (action_type, label.lower())
        if identity in seen:
            continue
        agent = catalog.select_agent(facts.organization_id, raw.get("agent_type") or ("SUPPORT" if action_type == CREATE_SUPPORT_TICKET else "SALES" if action_type == UPDATE_CONTACT else None))
        if agent is None:
            continue
        seen.add(identity)
        counters[action_type] += 1
        kind = _ACTION_KIND[action_type]
        actions.append(
            {
                "actionId": f"{kind}-{counters[action_type]:03d}",
                "actionType": action_type,
                "proposedByAgent": {"id": agent.id, "name": agent.name, "type": agent.type},
                "payload": payload,
                "confidence": _confidence(raw.get("confidence"), 0.7),
                "evidence": _evidence(raw.get("evidence")),
                "clarificationQuestions": questions[:_MAX_QUESTIONS],
            }
        )
    return actions


def explicit_meeting_fallback(text: str, facts: _JobFacts, catalog: AgentCatalogStore, number: int) -> dict[str, Any] | None:
    """Recover an explicit meeting when the model left it out of `actions`.

    Deliberately narrow: a meeting source, a meeting reference, a month/day, an
    AM/PM clock time, a known effective timezone, a future instant, and a real
    ACTIVE agent. It never guesses from a relative or ambiguous phrase."""
    if facts.source_type not in _SOURCE_PLATFORM or not facts.effective_timezone or facts.reference is None:
        return None
    normalized = " ".join(text.split())
    if not re.search(r"\b(meet|meeting|join)\b", normalized, re.IGNORECASE):
        return None
    date_match = _MONTH_DATE_RE.search(normalized)
    time_match = _TIME_RE.search(normalized)
    if not date_match or not time_match:
        return None
    month_name = next((name for name in _MONTH_NUMBER if re.search(rf"\b{name}\b", date_match.group(0), re.IGNORECASE)), None)
    day_text = date_match.group(1) or date_match.group(2)
    hour, minute = int(time_match.group(1)), int(time_match.group(2) or 0)
    if not month_name or not day_text or not 1 <= hour <= 12 or minute > 59:
        return None
    hour = (hour % 12) + (12 if time_match.group(3).lower() == "p" else 0)
    local_date = clean_local_date(f"{facts.reference.year:04d}-{_MONTH_NUMBER[month_name]:02d}-{int(day_text):02d}")
    starts_at = resolve_to_utc_iso8601(local_date, f"{hour:02d}:{minute:02d}:00", facts.effective_timezone)
    if starts_at is None or parse_instant(starts_at) <= facts.reference:
        return None
    agent = catalog.select_agent(facts.organization_id, "OPERATIONS")
    if agent is None:
        return None
    project = bool(re.search(r"\bproject\b", normalized, re.IGNORECASE))
    return {
        "actionId": f"meeting-{number:03d}",
        "actionType": SCHEDULE_MEETING,
        "proposedByAgent": {"id": agent.id, "name": agent.name, "type": agent.type},
        "payload": {
            "platform": _SOURCE_PLATFORM[facts.source_type],
            "title": "Project review meeting" if project else "Meeting",
            "agenda": "Review project progress, completion status, and timeline." if project else "Discuss the meeting topics from the transcript.",
            "startsAt": starts_at,
            "timezone": facts.effective_timezone,
            "durationMinutes": _DEFAULT_MEETING_MINUTES,
            "sendBot": True,
        },
        "confidence": 0.8,
        "evidence": [],
        "clarificationQuestions": [],
    }


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def normalize_sentiment(raw: Any) -> dict[str, float]:
    """Contract §6.6: three finite 0..100 numbers that sum to exactly 100 (±0.01)."""
    raw = raw if isinstance(raw, dict) else {}
    values = {}
    for key in ("positive", "neutral", "negative"):
        try:
            number = float(raw.get(key))
        except (TypeError, ValueError):
            number = 0.0
        values[key] = number if number == number and number > 0 and number != float("inf") else 0.0
    total = sum(values.values())
    if total <= 0:
        return {"positive": 0.0, "neutral": 100.0, "negative": 0.0}
    scaled = {key: round(value * 100 / total, 2) for key, value in values.items()}
    largest = max(scaled, key=scaled.get)
    scaled[largest] = round(scaled[largest] + (100 - sum(scaled.values())), 2)
    return scaled


def _score(value: Any, upper: float = 100.0) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return max(0.0, min(upper, number))


def build_analysis(args: dict[str, Any], actions: list[dict[str, Any]]) -> dict[str, Any]:
    pattern = args.get("pattern_detection") if isinstance(args.get("pattern_detection"), dict) else {}
    segments = []
    for raw in args.get("classified_segments") or []:
        if not isinstance(raw, dict) or str(raw.get("category", "")).upper() not in _SEGMENT_CATEGORIES:
            continue
        text = raw.get("text").strip()[:5_000] if isinstance(raw.get("text"), str) else ""
        if not text:
            continue
        segment: dict[str, Any] = {"id": f"segment-{len(segments) + 1:03d}", "category": str(raw["category"]).upper(), "text": text}
        if isinstance(raw.get("speaker"), str) and raw["speaker"].strip():
            segment["speaker"] = raw["speaker"].strip()[:200]
        start = _score(raw.get("start_time_seconds"), float("inf"))
        end = _score(raw.get("end_time_seconds"), float("inf"))
        if start is not None:
            segment["startTimeSeconds"] = start
        if end is not None and (start is None or end >= start):
            segment["endTimeSeconds"] = end
        if (confidence := _score(raw.get("confidence"), 1.0)) is not None:
            segment["confidence"] = confidence
        segments.append(segment)
        if len(segments) == 500:
            break

    risk = str(args.get("customer_risk_level") or "").strip().upper()
    overall = _score(args.get("overall_confidence"), 1.0)
    if overall is None and actions:
        overall = round(sum(a["confidence"] for a in actions) / len(actions), 4)
    # {text_summary, bullet_point}; an older-style `summary` paragraph still fills both.
    summary = structured_summary(args.get("text_summary") or args.get("summary"), args.get("summary_points"))
    health = _score(args.get("customer_health_score"))
    return {
        "summary": summary,
        "overallConfidence": overall,
        "sentimentAnalysis": {"score": normalize_sentiment(args.get("sentiment"))},
        "customerIntelligence": {
            "healthScore": health if health is not None else 50.0,
            "riskLevel": risk if risk in _RISK_LEVELS else "MEDIUM",
        },
        "patternDetection": {camel: value for key, camel in _PATTERN_KEYS.items() if (value := _score(pattern.get(key))) is not None},
        "classifiedSegments": segments,
    }


def empty_analysis() -> dict[str, Any]:
    """A source with no analyzable content is a genuine no-action result."""
    return {
        "summary": {"text_summary": "The source contained no analyzable content.", "bullet_point": []},
        "sentimentAnalysis": {"score": {"positive": 0.0, "neutral": 100.0, "negative": 0.0}},
        "customerIntelligence": {"healthScore": 50.0, "riskLevel": "LOW"},
        "patternDetection": {},
        "classifiedSegments": [],
    }


async def analyze_source(job: dict[str, Any], llm_client: LLMClient, catalog: AgentCatalogStore) -> dict[str, Any]:
    """`job` is the analyze-source request body (camelCase). Returns the raw
    response body: `{requestId, source, actions, analysis}`."""
    source = {"type": job["source"]["type"], "id": job["source"]["id"]}
    facts = _job_facts(job)
    text, has_content = build_source_text(source["type"], job.get("context") or {})
    if not has_content:
        return {"requestId": job["jobId"], "source": source, "actions": [], "analysis": empty_analysis()}

    turn = await llm_client.complete(
        system=build_analysis_system_prompt(source["type"]),
        messages=[{"role": "user", "content": _user_message(job, facts, text)}],
        tools=[build_analysis_tool_spec()],
        force_tool=ANALYSIS_TOOL_NAME,
    )
    if not turn.tool_calls:
        raise RuntimeError("The model did not return a structured source analysis.")
    args = turn.tool_calls[0].arguments if isinstance(turn.tool_calls[0].arguments, dict) else {}

    actions = build_actions(args, facts, catalog)
    if not any(a["actionType"] == SCHEDULE_MEETING for a in actions):
        fallback = explicit_meeting_fallback(text, facts, catalog, 1)
        if fallback is not None:
            actions.append(fallback)
    return {"requestId": job["jobId"], "source": source, "actions": actions, "analysis": build_analysis(args, actions)}
