"""Whitelisted action payloads (integration contract §7): CREATE_TASK,
SCHEDULE_MEETING, UPDATE_CONTACT (Noltra's own CRM) and CREATE_SUPPORT_TICKET.

Main Backend validates every proposal payload against an exact field whitelist, so
anything this service sends - from the analyzer, from a refinement, or echoed back
from a stored proposal - passes through these sanitizers first. A value that is the
wrong type or out of range is dropped rather than sent, never "fixed" with a guess.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CREATE_TASK = "CREATE_TASK"
SCHEDULE_MEETING = "SCHEDULE_MEETING"
UPDATE_CONTACT = "UPDATE_CONTACT"
CREATE_SUPPORT_TICKET = "CREATE_SUPPORT_TICKET"
ACTION_TYPES = (CREATE_TASK, SCHEDULE_MEETING, UPDATE_CONTACT, CREATE_SUPPORT_TICKET)

TASK_FIELDS = (
    "title", "description", "assignedToUserId", "department", "priority", "dueDate",
    "estimatedDurationMinutes", "stakeholderIds", "dependencies", "requiredAttachments",
    "reminder", "subtasks", "tags", "customerId",
)
MEETING_FIELDS = (
    "platform", "title", "agenda", "startsAt", "durationMinutes", "timezone", "invitees",
    "reminderMinutesBeforeStart", "sendBot", "botName", "customerId",
)
CONTACT_UPDATE_FIELDS = ("customerId", "leadStatus", "note")
TICKET_FIELDS = ("subject", "description", "category", "priority", "customerId")
FIELDS_BY_ACTION = {
    CREATE_TASK: TASK_FIELDS,
    SCHEDULE_MEETING: MEETING_FIELDS,
    UPDATE_CONTACT: CONTACT_UPDATE_FIELDS,
    CREATE_SUPPORT_TICKET: TICKET_FIELDS,
}
REQUIRED_FIELDS = {
    CREATE_TASK: ("title",),
    SCHEDULE_MEETING: ("platform", "title", "startsAt", "timezone"),
    UPDATE_CONTACT: (),  # its customerId only ever comes from Main Backend's match
    CREATE_SUPPORT_TICKET: ("subject", "description"),
}
DATETIME_FIELDS = frozenset({"startsAt", "dueDate"})

PRIORITIES = frozenset({"LOW", "MEDIUM", "HIGH"})
DEPARTMENTS = frozenset({"SALES", "FINANCE", "OPERATIONS", "SUPPORT", "DESIGN", "MARKETING", "OTHER"})
PLATFORMS = frozenset({"ZOOM", "GOOGLE_MEET"})
# Main Backend's CustomerLeadStatus and SupportTicketPriority enums.
LEAD_STATUSES = ("NEW", "CONTACTED", "QUALIFIED", "PROPOSAL", "HOT_LEAD", "NEGOTIATION", "CLOSED_WON", "CLOSED_LOST")
TICKET_PRIORITIES = ("LOW", "MEDIUM", "HIGH", "URGENT")

_STRICT_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
_EMAIL_FIND_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_OBJECT_ID_RE = re.compile(r"^[a-fA-F0-9]{24}$")
_LOCAL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LOCAL_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


# ---------------------------------------------------------------------------
# Scalar helpers
# ---------------------------------------------------------------------------


def is_strict_iso8601(value: Any) -> bool:
    """An absolute instant: a full date-time ending in `Z` or an explicit offset."""
    return parse_instant(value) is not None


def parse_instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not _STRICT_ISO_RE.match(value.strip()):
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def to_utc_iso(value: Any) -> str | None:
    instant = parse_instant(value)
    if instant is None:
        return None
    return instant.astimezone(dt_timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def is_valid_timezone(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > 100 or value != value.strip():
        return False
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def clean_local_date(value: Any) -> str | None:
    if not isinstance(value, str) or not _LOCAL_DATE_RE.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return None


def clean_local_time(value: Any) -> str | None:
    match = _LOCAL_TIME_RE.match(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    hour, minute, second = int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def normalize_platform(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    key = re.sub(r"[\s-]+", "_", value.strip().upper())
    if key in {"ZOOM", "ZOOM_MEETING"}:
        return "ZOOM"
    if key in {"GOOGLE_MEET", "MEET", "GOOGLE", "GMEET"}:
        return "GOOGLE_MEET"
    return None


def is_email(value: Any) -> bool:
    return isinstance(value, str) and bool(_EMAIL_RE.match(value.strip()))


def find_emails(text: Any) -> list[str]:
    return normalize_emails(_EMAIL_FIND_RE.findall(text)) if isinstance(text, str) else []


def normalize_emails(values: Any) -> list[str]:
    """Trimmed, lowercased, valid and unique - the exact `invitees` rule."""
    out: list[str] = []
    for value in values if isinstance(values, list) else []:
        if is_email(value):
            email = value.strip().lower()
            if email not in out:
                out.append(email)
    return out[:100]


def split_invitees(values: Any) -> tuple[list[str], list[str]]:
    """Separate real email addresses from display names. A name must become a
    clarification question, never an `invitees` entry."""
    emails: list[str] = []
    names: list[str] = []
    for value in values if isinstance(values, list) else []:
        if not isinstance(value, str) or not value.strip():
            continue
        (emails if is_email(value) else names).append(value.strip())
    return normalize_emails(emails), names


def _text(value: Any, max_length: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:max_length] if value else None


def _int(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or not low <= value <= high:
        return None
    return value


def _unique_strings(values: Any, *, max_items: int, max_length: int) -> list[str]:
    out: list[str] = []
    for value in values if isinstance(values, list) else []:
        text = _text(value, max_length)
        if text and text not in out:
            out.append(text)
    return out[:max_items]


def _titled_items(values: Any, key: str, *, with_due_date: bool = False) -> list[dict[str, Any]]:
    """`dependencies`, `requiredAttachments`, `subtasks`: accept a bare string or an object."""
    out: list[dict[str, Any]] = []
    for value in values if isinstance(values, list) else []:
        raw = {key: value} if isinstance(value, str) else value
        if not isinstance(raw, dict):
            continue
        label = _text(raw.get(key), 200)
        if not label:
            continue
        item: dict[str, Any] = {key: label}
        if isinstance(raw.get("isComplete"), bool):
            item["isComplete"] = raw["isComplete"]
        if with_due_date and is_strict_iso8601(raw.get("dueDate")):
            item["dueDate"] = to_utc_iso(raw["dueDate"])
        out.append(item)
    return out[:100]


# ---------------------------------------------------------------------------
# Payload sanitizers
# ---------------------------------------------------------------------------


def is_object_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_OBJECT_ID_RE.match(value.strip()))


def _customer_id(raw: dict[str, Any], payload: dict[str, Any]) -> None:
    if is_object_id(raw.get("customerId")):
        payload["customerId"] = raw["customerId"].strip()


def sanitize_task_payload(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    payload: dict[str, Any] = {}
    if title := _text(raw.get("title"), 200):
        payload["title"] = title
    if description := _text(raw.get("description"), 10_000):
        payload["description"] = description
    if isinstance(raw.get("assignedToUserId"), str) and _OBJECT_ID_RE.match(raw["assignedToUserId"].strip()):
        payload["assignedToUserId"] = raw["assignedToUserId"].strip()
    if isinstance(raw.get("department"), str) and raw["department"].strip().upper() in DEPARTMENTS:
        payload["department"] = raw["department"].strip().upper()
    if isinstance(raw.get("priority"), str) and raw["priority"].strip().upper() in PRIORITIES:
        payload["priority"] = raw["priority"].strip().upper()
    if due_date := to_utc_iso(raw.get("dueDate")):
        payload["dueDate"] = due_date
    if (minutes := _int(raw.get("estimatedDurationMinutes"), 0, 525_600)) is not None:
        payload["estimatedDurationMinutes"] = minutes
    if stakeholders := _unique_strings(raw.get("stakeholderIds"), max_items=100, max_length=100):
        payload["stakeholderIds"] = stakeholders
    if dependencies := _titled_items(raw.get("dependencies"), "title"):
        payload["dependencies"] = dependencies
    if attachments := _titled_items(raw.get("requiredAttachments"), "name"):
        payload["requiredAttachments"] = attachments
    if isinstance(raw.get("reminder"), dict):
        reminder: dict[str, Any] = {}
        if isinstance(raw["reminder"].get("enabled"), bool):
            reminder["enabled"] = raw["reminder"]["enabled"]
        if (lead := _int(raw["reminder"].get("minutesBeforeDue"), 0, 40_320)) is not None:
            reminder["minutesBeforeDue"] = lead
        if reminder:
            payload["reminder"] = reminder
    if subtasks := _titled_items(raw.get("subtasks"), "title", with_due_date=True):
        payload["subtasks"] = subtasks
    if tags := _unique_strings(raw.get("tags"), max_items=50, max_length=50):
        payload["tags"] = tags
    _customer_id(raw, payload)
    return payload


def sanitize_meeting_payload(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    payload: dict[str, Any] = {}
    if platform := normalize_platform(raw.get("platform")):
        payload["platform"] = platform
    if title := _text(raw.get("title"), 200):
        payload["title"] = title
    if agenda := _text(raw.get("agenda"), 2_000):
        payload["agenda"] = agenda
    if starts_at := to_utc_iso(raw.get("startsAt")):
        payload["startsAt"] = starts_at
    if (duration := _int(raw.get("durationMinutes"), 1, 1_440)) is not None:
        payload["durationMinutes"] = duration
    if is_valid_timezone(raw.get("timezone")):
        payload["timezone"] = raw["timezone"]
    if invitees := normalize_emails(raw.get("invitees")):
        payload["invitees"] = invitees
    if (reminder := _int(raw.get("reminderMinutesBeforeStart"), 0, 40_320)) is not None:
        payload["reminderMinutesBeforeStart"] = reminder
    if isinstance(raw.get("sendBot"), bool):
        payload["sendBot"] = raw["sendBot"]
    if bot_name := _text(raw.get("botName"), 100):
        payload["botName"] = bot_name
    _customer_id(raw, payload)
    return payload


def sanitize_contact_update_payload(raw: Any) -> dict[str, Any]:
    """UPDATE_CONTACT: a Noltra contact id plus a lead status and/or a note."""
    raw = raw if isinstance(raw, dict) else {}
    payload: dict[str, Any] = {}
    _customer_id(raw, payload)
    status = raw.get("leadStatus").strip().upper() if isinstance(raw.get("leadStatus"), str) else None
    if status in LEAD_STATUSES:
        payload["leadStatus"] = status
    if note := _text(raw.get("note"), 10_000):
        payload["note"] = note
    return payload


def sanitize_ticket_payload(raw: Any) -> dict[str, Any]:
    """CREATE_SUPPORT_TICKET: subject 3-200 chars, description up to 10,000."""
    raw = raw if isinstance(raw, dict) else {}
    payload: dict[str, Any] = {}
    subject = _text(raw.get("subject"), 200)
    if subject and len(subject) >= 3:
        payload["subject"] = subject
    if description := _text(raw.get("description"), 10_000):
        payload["description"] = description
    if category := _text(raw.get("category"), 100):
        payload["category"] = category
    priority = raw.get("priority").strip().upper() if isinstance(raw.get("priority"), str) else None
    if priority in TICKET_PRIORITIES:
        payload["priority"] = priority
    _customer_id(raw, payload)
    return payload


_SANITIZERS = {
    CREATE_TASK: sanitize_task_payload,
    SCHEDULE_MEETING: sanitize_meeting_payload,
    UPDATE_CONTACT: sanitize_contact_update_payload,
    CREATE_SUPPORT_TICKET: sanitize_ticket_payload,
}


def sanitize_payload(action_type: str, raw: Any) -> dict[str, Any]:
    return _SANITIZERS.get(action_type, sanitize_task_payload)(raw)


def field_is_satisfied(field: str, payload: dict[str, Any]) -> bool:
    if field in DATETIME_FIELDS:
        return is_strict_iso8601(payload.get(field))
    if field == "timezone":
        return is_valid_timezone(payload.get(field))
    if field == "platform":
        return payload.get(field) in PLATFORMS
    value = payload.get(field)
    return value is not None and value != "" and value != [] and value != {}


def missing_required_fields(action_type: str, payload: dict[str, Any]) -> list[str]:
    missing = [field for field in REQUIRED_FIELDS.get(action_type, ()) if not field_is_satisfied(field, payload)]
    if action_type == UPDATE_CONTACT and not payload.get("leadStatus") and not payload.get("note"):
        missing.append("note")
    return missing


def human_date(local_date: str) -> str:
    parsed = date.fromisoformat(local_date)
    return f"{parsed:%B} {parsed.day}, {parsed.year}"


def human_time(local_time: str) -> str:
    hour, minute = int(local_time[0:2]), int(local_time[3:5])
    return f"{(hour % 12) or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
