"""Analyzer behind `POST /api/v1/ai/jobs/analyze-source` (integration contract §6-§7).

The model identifies *what* was asked for; this module decides what is safe to
send. In particular:

- only CREATE_TASK and SCHEDULE_MEETING are proposed; email/CRM work stays in the
  narrative summary unless it is a concrete to-do ("send the quotation");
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
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .action_payloads import (
    CREATE_TASK,
    SCHEDULE_MEETING,
    DEPARTMENTS,
    PRIORITIES,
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
from .assistant_reply import (
    build_assistant_message,
    compose_content,
    facts_block,
    no_content_reply,
    unreadable_attachments,
)
from .llm import LLMClient
from .timeutils import resolve_to_utc_iso8601

ANALYSIS_TOOL_NAME = "submit_source_analysis"

_SOURCE_PLATFORM = {"GOOGLE_MEET": "GOOGLE_MEET", "ZOOM_MEETING": "ZOOM"}
# UNKNOWN = no grounded customer-risk evidence; healthScore is then only the neutral
# compatibility value 50 and must not be read as "healthy" (Chief of Staff contract §2).
_RISK_LEVELS = ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL")
_NEUTRAL_HEALTH_SCORE = 50.0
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
    if unreadable := unreadable_attachments(context):
        blocks.append(
            "ATTACHMENTS WITHOUT READABLE CONTENT (you have NOT read these; never describe their contents):\n"
            + "\n".join(f"- {name}" for name in unreadable)
        )
    if proposals:
        blocks.append("EXISTING PROPOSALS IN THIS CONVERSATION (never propose these again):\n" + json.dumps(proposals, ensure_ascii=False, default=str))
    blocks.append(facts_block(context))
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


def build_analysis_tool_spec(source_type: str | None = None) -> dict[str, Any]:
    score = {"type": "number", "minimum": 0, "maximum": 100}
    spec = {
        "type": "function",
        "function": {
            "name": ANALYSIS_TOOL_NAME,
            "description": "Submit the complete analysis of this source. Call exactly once.",
            "parameters": {
                "type": "object",
                "properties": {
                    "actions": {
                        "type": "array",
                        "description": "Distinct follow-up tasks and meetings that were requested or committed to. Empty when none.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "action_type": {"type": "string", "enum": [CREATE_TASK, SCHEDULE_MEETING]},
                                "agent_type": {"type": "string", "enum": sorted(AGENT_TYPES), "description": "The business domain best suited to own this action."},
                                "title": {"type": "string", "description": "Short actionable title, max 200 characters."},
                                "details": {"type": "string", "description": "Task description, or meeting agenda. Only what the source supports."},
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
                    "summary": {"type": "string"},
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
                "required": ["actions", "summary", "sentiment", "customer_health_score", "customer_risk_level", "pattern_detection"],
                "additionalProperties": False,
            },
        },
    }
    if source_type == "USER_MESSAGE":
        parameters = spec["function"]["parameters"]
        parameters["properties"]["assistant_reply"] = {
            "type": "string",
            "description": (
                "Your conversational reply to the user (plain text or Markdown). Do NOT list or describe the proposed "
                "actions or their open questions - the service appends that from `actions`. Never claim anything was "
                "created, scheduled, sent, approved, or saved."
            ),
        }
        parameters["properties"]["email_suggestion"] = {
            "type": "object",
            "description": "Only when the user asks for email wording: unsaved suggested text. It is never sent or saved.",
            "properties": {"to_name": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
            "required": ["body"],
            "additionalProperties": False,
        }
        parameters["required"] = [*parameters["required"], "assistant_reply"]
    return spec


def build_analysis_system_prompt(source_type: str) -> str:
    kind = "a chat message sent to the business's AI Chief of Staff" if source_type == "USER_MESSAGE" else "a meeting or phone call transcript"
    message_rules = """
CHAT MESSAGE RULES
- Propose actions requested in the LATEST USER MESSAGE. Earlier user messages whose
  processingStatus shows they were never processed may also be included.
- Never propose an action that duplicates an EXISTING PROPOSAL.
- If the latest message only answers an existing proposal's open question, propose nothing.

ASSISTANT REPLY (assistant_reply)
- Always write a helpful, concise reply to the latest message, even when nothing is actionable.
- Do not describe the proposed actions or repeat their open questions; the service appends an
  exact list of proposals and questions after your reply.
- You only propose. Never say a task, meeting, calendar event, approval, email, or draft was
  created, scheduled, sent, approved, or saved.
- Answer questions about the organization (tasks, meetings, calendar, customers, CRM, sales,
  finance, vendors, agent activity) ONLY from the AUTHORIZED ORGANIZATION FACTS block. When the
  needed data is absent, UNAVAILABLE, or only PARTIAL, say exactly which data you do not have;
  never estimate or invent it. AVAILABLE with no items is a real zero.
- Never describe the contents of an attachment listed as without readable content.
- Email is not an action. If the user wants email wording, put it in email_suggestion; it is
  shown as unsaved text only.
""" if source_type == "USER_MESSAGE" else ""
    return f"""You are the analysis engine of a small business's AI Chief of Staff. You are reading
{kind}. You never execute anything: every action you return is only a proposal
that a human must approve.

ACTIONS - exactly two kinds exist
- CREATE_TASK: a concrete to-do someone must do ("send the quotation", "prepare the report").
- SCHEDULE_MEETING: a meeting that should be scheduled.
- Sending an email, updating a CRM, or similar: if it is a concrete to-do, return it as a
  CREATE_TASK; otherwise mention it only in the summary. Never invent other action kinds.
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
- customer_risk_level: UNKNOWN when the source has no real evidence about a customer
  relationship (typical for internal chat); then customer_health_score must be 50, a neutral
  placeholder that is not a finding. Otherwise customer_health_score 0-100 (higher is healthier).
  This describes this single source only, never a customer-wide trend.
- pattern_detection: 0-100 per signal; omit a signal you cannot judge.
- classified_segments: verbatim excerpts tagged OBJECTION, COMMITMENT, or ACTION_ITEM.
- summary: a few plain sentences, including any narrative-only follow-ups.
- Base everything strictly on the source.

Call `{ANALYSIS_TOOL_NAME}` exactly once."""


def _reference_line(facts: _JobFacts) -> str:
    if facts.reference is None:
        return "Reference time: unknown - omit any relative date you cannot resolve."
    if facts.effective_timezone:
        local = facts.reference.astimezone(ZoneInfo(facts.effective_timezone))
        tomorrow = local.date() + timedelta(days=1)
        return (
            f"Reference time: {facts.reference.isoformat()}. In the effective timezone "
            f"{facts.effective_timezone} that is {local:%A}, {human_date(local.date().isoformat())} "
            f"(local date {local.date().isoformat()}, local time {local:%H:%M}). "
            f"'Today' is local date {local.date().isoformat()}; 'tomorrow' is local date {tomorrow.isoformat()}."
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
    source_type = job["source"]["type"]
    return _JobFacts(
        organization_id=job["organizationId"],
        source_type=source_type,
        effective_timezone=timezone,
        reference=parse_instant(context.get("occurredAt")) or parse_instant(job.get("generatedAt")),
        default_platform=_SOURCE_PLATFORM.get(source_type) or normalize_platform(meeting.get("platform")),
        participant_emails=participant_emails,
    )


def _question(qid: str, field_name: str, question: str, input_type: str) -> dict[str, Any]:
    return {"id": qid[:128], "field": field_name, "question": question[:2_000], "inputType": input_type, "required": True}


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:60]


_RELATIVE_DAY_RES = (
    (re.compile(r"\bday\s+after\s+tomorrow\b", re.IGNORECASE), 2),
    (re.compile(r"\btomorrow\b", re.IGNORECASE), 1),
    (re.compile(r"\b(?:today|tonight)\b", re.IGNORECASE), 0),
)
_EXPLICIT_DATE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}\b|\b(?:" + "|".join(_MONTH_NUMBER) + r")\b|\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b",
    re.IGNORECASE,
)


def _relative_local_date(raw: dict[str, Any], facts: _JobFacts, local_date: str | None) -> str | None:
    """"Today"/"tomorrow" is resolved from the reference instant in the effective
    timezone, not by the model: near midnight the UTC date and the local date differ,
    which is how "due tomorrow" previously landed on the wrong day. Applied only when
    the model gave a date and its evidence uses a relative word and no explicit date."""
    if local_date is None or facts.reference is None or not facts.effective_timezone:
        return local_date
    quoted = " ".join(q for q in raw.get("evidence") or [] if isinstance(q, str))
    if not quoted or _EXPLICIT_DATE_RE.search(quoted):
        return local_date
    for pattern, offset in _RELATIVE_DAY_RES:
        if pattern.search(quoted):
            local_today = facts.reference.astimezone(ZoneInfo(facts.effective_timezone)).date()
            return (local_today + timedelta(days=offset)).isoformat()
    return local_date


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
    local_date = local_date if stated_tz else _relative_local_date(raw, facts, local_date)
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
    local_date = local_date if stated_tz else _relative_local_date(raw, facts, local_date)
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


def build_actions(args: dict[str, Any], facts: _JobFacts, catalog: AgentCatalogStore) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    counters = {CREATE_TASK: 0, SCHEDULE_MEETING: 0}
    seen: set[tuple[str, str]] = set()
    for raw in (args.get("actions") or [])[:_MAX_ACTIONS]:
        if not isinstance(raw, dict) or raw.get("action_type") not in counters:
            continue
        action_type = raw["action_type"]
        if action_type == SCHEDULE_MEETING:
            payload, questions = _meeting_action(raw, facts)
        else:
            payload, questions = _task_action(raw, facts)
        if not payload.get("title"):
            continue
        identity = (action_type, payload["title"].lower())
        if identity in seen:
            continue
        agent = catalog.select_agent(facts.organization_id, raw.get("agent_type"))
        if agent is None:
            continue
        seen.add(identity)
        counters[action_type] += 1
        kind = "meeting" if action_type == SCHEDULE_MEETING else "task"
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
    summary = args.get("summary").strip()[:10_000] if isinstance(args.get("summary"), str) else ""
    health = _score(args.get("customer_health_score"))
    risk = risk if risk in _RISK_LEVELS else "UNKNOWN"
    if risk == "UNKNOWN" or health is None:
        health = _NEUTRAL_HEALTH_SCORE
    return {
        "summary": summary or None,
        "overallConfidence": overall,
        "sentimentAnalysis": {"score": normalize_sentiment(args.get("sentiment"))},
        "customerIntelligence": {
            "healthScore": health,
            "riskLevel": risk,
        },
        "patternDetection": {camel: value for key, camel in _PATTERN_KEYS.items() if (value := _score(pattern.get(key))) is not None},
        "classifiedSegments": segments,
    }


def empty_analysis() -> dict[str, Any]:
    """A source with no analyzable content is a genuine no-action result."""
    return {
        "summary": "The source contained no analyzable content.",
        "sentimentAnalysis": {"score": {"positive": 0.0, "neutral": 100.0, "negative": 0.0}},
        "customerIntelligence": {"healthScore": _NEUTRAL_HEALTH_SCORE, "riskLevel": "UNKNOWN"},
        "patternDetection": {},
        "classifiedSegments": [],
    }


def _reply_agent(catalog: AgentCatalogStore, organization_id: str):
    """The replying agent is a synchronized, routable (ACTIVE, non-stale) catalog agent:
    CHIEF_OF_STAFF first, then the catalog's deterministic fallbacks."""
    agent = catalog.select_agent(organization_id, "CHIEF_OF_STAFF")
    if agent is None:
        raise RuntimeError("No ACTIVE catalog agent is available to reply to the user message.")
    return agent


async def analyze_source(job: dict[str, Any], llm_client: LLMClient, catalog: AgentCatalogStore) -> dict[str, Any]:
    """`job` is the analyze-source request body (camelCase). Returns the raw
    response body: `{requestId, source, actions, analysis}`, plus `assistantMessage`
    for USER_MESSAGE sources only."""
    source = {"type": job["source"]["type"], "id": job["source"]["id"]}
    is_message = source["type"] == "USER_MESSAGE"
    context = job.get("context") or {}
    facts = _job_facts(job)
    text, has_content = build_source_text(source["type"], context)
    if not has_content:
        result = {"requestId": job["jobId"], "source": source, "actions": [], "analysis": empty_analysis()}
        if is_message:
            agent = _reply_agent(catalog, facts.organization_id)
            result["assistantMessage"] = build_assistant_message(job["jobId"], no_content_reply(context), agent)
        return result

    turn = await llm_client.complete(
        system=build_analysis_system_prompt(source["type"]),
        messages=[{"role": "user", "content": _user_message(job, facts, text)}],
        tools=[build_analysis_tool_spec(source["type"])],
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
    result = {"requestId": job["jobId"], "source": source, "actions": actions, "analysis": build_analysis(args, actions)}
    if is_message:
        content = compose_content(args, actions, unreadable_attachments(context))
        result["assistantMessage"] = build_assistant_message(job["jobId"], content, _reply_agent(catalog, facts.organization_id))
    return result
