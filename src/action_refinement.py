"""Refinement behind `POST /api/v1/ai/actions/refine` (integration contract §8).

Invariants enforced here rather than trusted to the model:
- `actionId`, `actionType` and the `proposedByAgent` snapshot are echoed unchanged;
- the returned payload is complete and whitelisted, never a merge patch;
- only fields that an answered question asked about may change;
- every question whose id has no answer yet is returned again;
- an answered question whose field is still unresolved is asked again;
- date/time instants are computed deterministically, never by the model.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone as dt_timezone
from typing import Any

from .action_payloads import (
    DATETIME_FIELDS,
    FIELDS_BY_ACTION,
    SCHEDULE_MEETING,
    clean_local_date,
    clean_local_time,
    field_is_satisfied,
    find_emails,
    is_strict_iso8601,
    is_valid_timezone,
    missing_required_fields,
    normalize_emails,
    normalize_platform,
    parse_instant,
    sanitize_payload,
    to_utc_iso,
)
from .llm import LLMClient
from .timeutils import resolve_to_utc_iso8601

REFINE_TOOL_NAME = "resolve_action_clarification"
_MAX_QUESTIONS = 10
_DEFAULT_MEETING_MINUTES = 30


def _utcnow() -> datetime:
    return datetime.now(dt_timezone.utc)


def build_refine_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": REFINE_TOOL_NAME,
            "description": (
                "Turn clarification answers into action payload values. Only fill a field you can "
                "determine with certainty from the answers; never invent a date, time, or timezone."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "payload_updates": {
                        "type": "object",
                        "description": (
                            "Values for the fields the answered questions asked about, using the payload's own "
                            "field names (e.g. invitees as an array of email addresses, platform as ZOOM or "
                            "GOOGLE_MEET). Never put startsAt or dueDate here - use date_time_resolution."
                        ),
                    },
                    "date_time_resolution": {
                        "type": "object",
                        "description": "Only when an answer resolves startsAt or dueDate. Give the pieces you read; never a final timestamp.",
                        "properties": {
                            "field": {"type": "string", "enum": sorted(DATETIME_FIELDS)},
                            "local_date": {"type": "string", "description": "YYYY-MM-DD, from the answer or its question text."},
                            "local_time": {"type": "string", "description": "24-hour HH:MM, only if stated."},
                            "timezone": {"type": "string", "description": "IANA name, ONLY if explicitly stated in the answer or its question. Omit otherwise."},
                        },
                        "additionalProperties": False,
                    },
                    "resolved": {"type": "boolean", "description": "True only if the answers fully resolve the asked fields."},
                    "clarification_questions": {
                        "type": "array",
                        "description": "Follow-up questions for anything an answer left missing or ambiguous.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "field": {"type": "string"},
                                "question": {"type": "string"},
                                "inputType": {"type": "string"},
                                "required": {"type": "boolean"},
                            },
                            "required": ["id", "field", "question"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["payload_updates", "resolved", "clarification_questions"],
                "additionalProperties": False,
            },
        },
    }


def _question(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    qid, field_name, text = raw.get("id"), raw.get("field"), raw.get("question")
    if not all(isinstance(v, str) and v.strip() for v in (qid, field_name, text)):
        return None
    question: dict[str, Any] = {"id": qid.strip()[:128], "field": field_name.strip()[:200], "question": text.strip()[:2_000], "required": raw.get("required") is not False}
    if isinstance(raw.get("inputType"), str) and raw["inputType"].strip():
        question["inputType"] = raw["inputType"].strip().lower()[:32]
    return question


def _unique_questions(values: Any) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for raw in values if isinstance(values, list) else []:
        question = _question(raw)
        if question and question["id"] not in out:
            out[question["id"]] = question
    return list(out.values())


def _satisfied(question: dict[str, Any], action_type: str, payload: dict[str, Any], invitee_answers: dict[str, list[str]]) -> bool:
    field_name = question["field"]
    if field_name not in FIELDS_BY_ACTION.get(action_type, ()):
        return True  # not a payload field: the recorded answer is the resolution
    if field_name == "invitees":
        return bool(invitee_answers.get(question["id"]))
    return field_is_satisfied(field_name, payload)


def _apply_deterministic_answers(action_type: str, payload: dict[str, Any], answered: list[dict[str, Any]], answers: dict[str, str], invitee_answers: dict[str, list[str]]) -> None:
    """Resolve answers that need no interpretation: an absolute ISO instant, email
    addresses, a platform name, or an IANA timezone."""
    for question in answered:
        answer, field_name = answers[question["id"]].strip(), question["field"]
        if field_name in DATETIME_FIELDS and is_strict_iso8601(answer):
            payload[field_name] = to_utc_iso(answer)
        elif field_name == "invitees" and action_type == SCHEDULE_MEETING:
            emails = find_emails(answer)
            invitee_answers[question["id"]] = emails
            payload["invitees"] = normalize_emails([*payload.get("invitees", []), *emails])
        elif field_name == "platform" and action_type == SCHEDULE_MEETING:
            lowered = answer.lower()
            platform = normalize_platform(answer) or ("ZOOM" if "zoom" in lowered else "GOOGLE_MEET" if "meet" in lowered or "google" in lowered else None)
            if platform:
                payload["platform"] = platform
        elif field_name == "timezone" and is_valid_timezone(answer):
            payload["timezone"] = answer


async def _resolve_with_model(
    llm_client: LLMClient,
    action_type: str,
    payload: dict[str, Any],
    questions: list[dict[str, Any]],
    answers: dict[str, str],
    unresolved: list[dict[str, Any]],
) -> dict[str, Any]:
    system = (
        f"You resolve clarification answers for a proposed {action_type} action. Never fabricate a "
        "date, time, timezone, or email address the user did not state, and never compute a UTC "
        "timestamp - extract local date, local time, and an explicitly stated timezone as separate "
        "pieces. Ask a follow-up question for anything still missing or ambiguous."
    )
    user_message = json.dumps(
        {
            "actionType": action_type,
            "currentPayload": payload,
            "allQuestions": questions,
            "answers": answers,
            "questionsToResolve": unresolved,
        },
        ensure_ascii=False,
    )
    turn = await llm_client.complete(
        system=system,
        messages=[{"role": "user", "content": user_message}],
        tools=[build_refine_tool_spec()],
        force_tool=REFINE_TOOL_NAME,
    )
    if not turn.tool_calls:
        raise RuntimeError("The model did not return a clarification resolution.")
    return turn.tool_calls[0].arguments if isinstance(turn.tool_calls[0].arguments, dict) else {}


async def refine_action(
    llm_client: LLMClient,
    *,
    action_id: str,
    proposal: dict[str, Any],
    clarification: dict[str, str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """`proposal` is the Main Backend proposal (camelCase). Returns the raw `action`."""
    action_type = proposal["actionType"]
    allowed_fields = FIELDS_BY_ACTION[action_type]
    payload = sanitize_payload(action_type, proposal.get("payload"))
    questions = _unique_questions(proposal.get("clarificationQuestions"))
    answers = {str(k): str(v) for k, v in (proposal.get("clarificationAnswers") or {}).items() if v is not None}
    answers[clarification["questionId"]] = clarification["answer"]
    answered = [q for q in questions if q["id"] in answers]
    invitee_answers: dict[str, list[str]] = {}

    _apply_deterministic_answers(action_type, payload, answered, answers, invitee_answers)
    unresolved = [q for q in answered if not _satisfied(q, action_type, payload, invitee_answers)]

    follow_ups: list[dict[str, Any]] = []
    if unresolved:
        args = await _resolve_with_model(llm_client, action_type, payload, questions, answers, unresolved)
        asked = {q["field"] for q in unresolved}
        updates = args.get("payload_updates") if isinstance(args.get("payload_updates"), dict) else {}
        for key, value in updates.items():
            if key not in asked or key not in allowed_fields or key in DATETIME_FIELDS or key == "customerId" or value is None:
                continue  # never overwrite a field nobody asked about
            if key == "invitees":
                added = [e for e in normalize_emails(value if isinstance(value, list) else [value]) if e not in payload.get("invitees", [])]
                payload["invitees"] = normalize_emails([*payload.get("invitees", []), *added])
                for question in unresolved:
                    if question["field"] == "invitees" and added:
                        invitee_answers[question["id"]] = added
            else:
                payload[key] = value

        resolution = args.get("date_time_resolution") if isinstance(args.get("date_time_resolution"), dict) else {}
        target = resolution.get("field")
        if target in asked and target in allowed_fields and target in DATETIME_FIELDS:
            stated_tz = resolution.get("timezone") if is_valid_timezone(resolution.get("timezone")) else None
            timezone = stated_tz or (payload.get("timezone") if action_type == SCHEDULE_MEETING else None)
            local_date, local_time = clean_local_date(resolution.get("local_date")), clean_local_time(resolution.get("local_time"))
            if target == "dueDate" and local_date and not local_time:
                local_time = "23:59:59"  # due by the end of that local day
            if resolved_at := resolve_to_utc_iso8601(local_date, local_time, timezone):
                payload[target] = resolved_at
                if stated_tz and action_type == SCHEDULE_MEETING:
                    payload["timezone"] = stated_tz

        payload = sanitize_payload(action_type, payload)
        follow_ups = _unique_questions(args.get("clarification_questions"))

    if action_type == SCHEDULE_MEETING:
        payload.setdefault("durationMinutes", _DEFAULT_MEETING_MINUTES)
        payload.setdefault("sendBot", True)

    remaining = [q for q in questions if q["id"] not in answers or not _satisfied(q, action_type, payload, invitee_answers)]

    starts_at = parse_instant(payload.get("startsAt"))
    if action_type == SCHEDULE_MEETING and starts_at is not None and starts_at <= (now or _utcnow()):
        del payload["startsAt"]  # execution would fail on an elapsed start
        if not any(q["field"] == "startsAt" for q in remaining):
            remaining.append({"id": "meeting-start-time", "field": "startsAt", "question": "That start time has already passed. When should the meeting start?", "inputType": "datetime", "required": True})

    ids = {q["id"] for q in remaining}
    covered = {q["field"] for q in remaining}
    for question in follow_ups:
        if question["id"] not in ids and question["field"] not in covered and not _satisfied(question, action_type, payload, {}):
            remaining.append(question)
            ids.add(question["id"])
            covered.add(question["field"])
    for field_name in missing_required_fields(action_type, payload):
        if field_name not in covered:
            remaining.append({"id": f"missing-{field_name}", "field": field_name, "question": f"What is the {field_name} for this {action_type.lower().replace('_', ' ')}?", "inputType": "datetime" if field_name in DATETIME_FIELDS else "text", "required": True})

    evidence = [
        {"text": item["text"].strip()[:5_000]}
        for item in proposal.get("evidence") or []
        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip()
    ]
    remaining = remaining[:_MAX_QUESTIONS]
    return {
        "actionId": action_id,
        "actionType": action_type,
        "proposedByAgent": proposal["proposedByAgent"],
        "payload": payload,
        "confidence": 0.9 if not remaining else 0.6,
        "evidence": evidence,
        "clarificationQuestions": remaining,
    }
