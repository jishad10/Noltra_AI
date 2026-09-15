from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from src.agent_catalog import AgentCatalogEntry, AgentCatalogError, AgentCatalogStore, fetch_and_reconcile
from src.ai_gateway import AIGatewayError, BackendAIGateway
from src.briefing import generate_daily_briefing
from src.call_analysis import RecordingAnalyzer, RecordingAnalysisResult
from src.config import settings
from src.llm import LLMClient
from src.timeutils import resolve_to_utc_iso8601
from src.types import RequestContext

from ..auth import require_ai_service
from ..deps import get_agent_catalog, get_llm_client, get_memory, get_registry
from ..deps import get_orchestrator
from ..schemas import (
    ActionAgentRef,
    AgentEventRequest,
    AgentEventResponse,
    AIAgentRef,
    AgentHeartbeatRequest,
    AnalysisSnapshotOut,
    ClarificationQuestionOut,
    ClassifiedSegmentOut,
    CustomerIntelligenceSnapshot,
    ExecutionResultRequest,
    ExecutiveBriefingJobOut,
    ExecutiveBriefingJobRequest,
    JobEventRequest,
    MessageReplyJobOut,
    MessageReplyJobRequest,
    PatternDetectionSnapshot,
    ProposedActionOut,
    RefineActionRequest,
    RefineActionResponse,
    SentimentAnalysisSnapshot,
    SentimentScoreOutV2,
    SourceAnalysisJobRequest,
    SourceAnalysisJobResponse,
)

router = APIRouter(prefix="/api/v1/ai", tags=["ai gateway"])

# Maps this service's internal specialist agents to the Main Backend AgentCategory
# their proposals should be attributed to when picking a proposedByAgent from the
# synchronized catalog (contract §0.3).
_AGENT_NAME_TO_CATEGORY: dict[str, str] = {
    "sales_agent": "SALES",
    "operations_agent": "OPERATIONS",
    "support_agent": "SUPPORT",
    "marketing_agent": "MARKETING",
    "strategy_agent": "STRATEGY",
    "design_agent": "DESIGN",
}

_ISO_8601_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")

_MONTH_NUMBER = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}
_MONTH_DATE_RE = re.compile(
    r"\b(?:" + "|".join(_MONTH_NUMBER) + r")\s+(\d{1,2})\b|\b(\d{1,2})\s+(?:"
    + "|".join(_MONTH_NUMBER) + r")\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(r"\b(\d{1,2})(?:\s*:\s*(\d{2}))?\s*([ap])\.?m\.?\b", re.IGNORECASE)

REFINE_TOOL_NAME = "resolve_action_clarification"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")


def _split_invitees(attendees: Any) -> tuple[list[str], list[str]]:
    """Contract: `invitees` carries email addresses only. The extraction tool accepts
    "names/emails", so a display name like "Hassan" has to be separated out and asked
    about rather than sent to the backend as an invitee."""
    emails: list[str] = []
    names: list[str] = []
    for entry in attendees if isinstance(attendees, list) else []:
        if isinstance(entry, str) and entry.strip():
            value = entry.strip()
            (emails if _EMAIL_RE.match(value) else names).append(value)
    return emails, names


def _gateway() -> BackendAIGateway:
    return BackendAIGateway()


def _as_prompt_context(context: dict[str, Any]) -> str:
    """Provide bounded business metadata to the model without forwarding URLs/secrets."""
    safe = {key: value for key, value in context.items() if key not in {"audio", "credentials", "tokens", "accessToken"}}
    return json.dumps(safe, ensure_ascii=False, default=str)[:12_000]


def _is_strict_iso8601(value: Any) -> bool:
    """The contract requires strict ISO-8601 datetimes (with an explicit offset or Z);
    a relative phrase or bare time must never reach a proposal payload."""
    if not isinstance(value, str) or not _ISO_8601_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _duration_minutes(start: str, end: str) -> int | None:
    try:
        start_at = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end_at = datetime.fromisoformat(end.replace("Z", "+00:00"))
        minutes = round((end_at - start_at).total_seconds() / 60)
        return minutes if minutes > 0 else None
    except (TypeError, ValueError):
        return None


def _action_id(request_id: str, kind: str, number: int) -> str:
    # Deterministic and stable on retry: the same job/proposal always reproduces the same id.
    return re.sub(r"[^a-zA-Z0-9._-]", "-", f"{request_id}-{kind}-{number:03d}")[:200]


def _run_event(organization_id: str, run_id: str, status: str, progress: int, summary: str, *, source: dict[str, str] | None = None) -> dict[str, Any]:
    """Build the shared-contract run lifecycle event used by chat and briefing jobs."""
    return {
        "organizationId": organization_id,
        "runId": run_id,
        "agent": {"id": "strategy-agent", "name": "Strategy Agent"},
        "agentSpecialty": "STRATEGY",
        "type": "CHAT" if source and source["type"] == "USER_MESSAGE" else "EXECUTIVE_BRIEFING",
        "status": status,
        "source": source,
        "progress": progress,
        "summary": summary,
        "occurredAt": datetime.now().astimezone().isoformat(),
        "metadata": {},
    }


def _message_text(context: dict[str, Any], message_id: str) -> tuple[str, str]:
    """Accept the contract's current message object plus harmless backend shape variants."""
    message = context.get("message") or context.get("sourceMessage")
    if not isinstance(message, dict):
        messages = context.get("messages") or context.get("history") or []
        if isinstance(messages, list):
            message = next((item for item in messages if isinstance(item, dict) and str(item.get("id") or item.get("_id")) == message_id), None)
    if not isinstance(message, dict) or not isinstance(message.get("content"), str) or not message["content"].strip():
        raise HTTPException(status_code=422, detail="The backend message context has no user message content.")
    conversation = context.get("conversation")
    conversation_id = context.get("conversationId") or message.get("conversationId")
    if not conversation_id and isinstance(conversation, dict):
        conversation_id = conversation.get("id") or conversation.get("_id")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise HTTPException(status_code=422, detail="The backend message context has no conversation id.")
    return message["content"].strip(), conversation_id


def _select_proposed_by_agent(catalog: AgentCatalogStore, organization_id: str, internal_agent_name: str) -> ActionAgentRef | None:
    """Section 0.3: select an ACTIVE agent from this organization's synchronized
    catalog. Never invents an identity - if no suitable active agent exists yet
    (e.g. the catalog hasn't been synchronized for this organization), the caller
    must drop the action rather than fabricate one."""
    category = _AGENT_NAME_TO_CATEGORY.get(internal_agent_name, "CUSTOM")
    entry: AgentCatalogEntry | None = catalog.get_active_agent(organization_id, category) or catalog.get_any_active_agent(organization_id)
    if entry is None:
        return None
    return ActionAgentRef(id=entry.id, name=entry.name, type=entry.type)


def _task_to_action(
    job: SourceAnalysisJobRequest,
    task: Any,
    counters: dict[str, int],
    timezone: str | None,
    catalog: AgentCatalogStore,
) -> ProposedActionOut | None:
    """Translate one extracted task into a CREATE_TASK or SCHEDULE_MEETING action.
    Never fabricates a date: an unresolvable meeting time becomes a clarification
    question instead of a guess."""
    body = task.required_body
    agent = _select_proposed_by_agent(catalog, job.organization_id, task.agent_name)
    if agent is None:
        return None

    if task.tool_name == "tasks.create_task":
        due_date = body.get("due_date")
        payload = {
            "title": body["title"],
            "description": body.get("description"),
            "priority": "HIGH" if task.risk_level in {"high", "critical"} else "MEDIUM",
            "dueDate": due_date if _is_strict_iso8601(due_date) else None,
        }
        counters["task"] += 1
        return ProposedActionOut(
            actionId=_action_id(job.job_id, "task", counters["task"]),
            actionType="CREATE_TASK",
            proposedByAgent=agent,
            payload={key: value for key, value in payload.items() if value is not None},
            confidence=0.8,
            evidence=[],
        )

    if task.tool_name == "calendar.create_event":
        # A meeting platform can only be inferred for actual Zoom/Meet sources.
        platform = {"ZOOM_MEETING": "ZOOM", "GOOGLE_MEET": "GOOGLE_MEET"}.get(job.source.type)
        if not platform:
            return None
        start_time = body.get("start_time")
        resolved_timezone = body.get("timezone") or timezone
        invitees, unresolved_invitees = _split_invitees(body.get("attendees"))
        counters["meeting"] += 1
        action_id = _action_id(job.job_id, "meeting", counters["meeting"])
        payload = {
            "platform": platform,
            "title": body["title"],
            "agenda": body.get("description"),
            "timezone": resolved_timezone,
            "invitees": invitees,
            "reminderMinutesBeforeStart": body.get("reminder_minutes_before_start"),
            "sendBot": True,
            "durationMinutes": _duration_minutes(start_time or "", body.get("end_time", "")) or 30,
        }
        clarification_questions: list[ClarificationQuestionOut] = []
        if _is_strict_iso8601(start_time):
            payload["startsAt"] = start_time
        else:
            # The transcript mentioned a meeting but no exact absolute time could be
            # computed for it (e.g. it depends on info the caller didn't state) -
            # ask rather than invent a startsAt.
            clarification_questions.append(
                ClarificationQuestionOut(
                    id="meeting-start-time",
                    field="startsAt",
                    question="What date and time should this meeting start? Please include a timezone.",
                    inputType="datetime",
                    required=True,
                )
            )
        if not resolved_timezone:
            # Never hard-code a fallback timezone (contract §2/effectiveTimezone
            # rule) - ask instead of guessing Asia/Dhaka, UTC, or anything else.
            clarification_questions.append(
                ClarificationQuestionOut(
                    id="meeting-timezone",
                    field="timezone",
                    question="What IANA timezone should this meeting be scheduled in (e.g. America/New_York)?",
                    inputType="text",
                    required=True,
                )
            )
        if unresolved_invitees:
            clarification_questions.append(
                ClarificationQuestionOut(
                    id="meeting-invitee-emails",
                    field="invitees",
                    question=f"What are the email addresses for {', '.join(unresolved_invitees)}?",
                    inputType="text",
                    required=True,
                )
            )
        return ProposedActionOut(
            actionId=action_id,
            actionType="SCHEDULE_MEETING",
            proposedByAgent=agent,
            payload={key: value for key, value in payload.items() if value is not None},
            confidence=0.88 if not clarification_questions else 0.5,
            evidence=[],
            clarificationQuestions=clarification_questions or None,
        )

    # Every other actionable tool (email, CRM, support, reminder) is still a requested
    # outcome, so it becomes an approval-gated CREATE_TASK rather than being dropped -
    # "send the quotation" has to reach the backend as an action, not vanish.
    title = task.name.strip()
    if not title:
        return None
    description = next(
        (
            body[key].strip()
            for key in ("description", "body", "notes", "message", "content", "summary")
            if isinstance(body.get(key), str) and body[key].strip()
        ),
        None,
    )
    due_date = body.get("due_date")
    counters["task"] += 1
    payload = {
        "title": title,
        "description": description,
        "priority": "HIGH" if task.risk_level in {"high", "critical"} else "MEDIUM",
        "dueDate": due_date if _is_strict_iso8601(due_date) else None,
    }
    return ProposedActionOut(
        actionId=_action_id(job.job_id, "task", counters["task"]),
        actionType="CREATE_TASK",
        proposedByAgent=agent,
        payload={key: value for key, value in payload.items() if value is not None},
        confidence=0.75,
        evidence=[],
    )


def _explicit_meeting_fallback(
    job: SourceAnalysisJobRequest,
    transcript: str,
    counters: dict[str, int],
    timezone: str | None,
    catalog: AgentCatalogStore,
) -> ProposedActionOut | None:
    """Recover an explicit meeting when the LLM omitted its task record.

    The guard intentionally requires a meeting reference, month/day, AM/PM time,
    effective timezone, and a real ACTIVE backend agent. It never guesses from a
    relative or ambiguous phrase.
    """
    if job.source.type not in {"GOOGLE_MEET", "ZOOM_MEETING"} or not timezone:
        return None
    normalized = " ".join(transcript.split())
    if not re.search(r"\b(meet|meeting|join)\b", normalized, re.IGNORECASE):
        return None
    date_match = _MONTH_DATE_RE.search(normalized)
    time_match = _TIME_RE.search(normalized)
    if not date_match or not time_match:
        return None
    month_name = next((name for name in _MONTH_NUMBER if re.search(rf"\b{name}\b", date_match.group(0), re.IGNORECASE)), None)
    day_text = date_match.group(1) or date_match.group(2)
    if not month_name or not day_text:
        return None
    try:
        occurred = datetime.fromisoformat((job.context.occurred_at or "").replace("Z", "+00:00"))
        day = int(day_text)
        hour = int(time_match.group(1))
        minute = int(time_match.group(2) or 0)
        if not 1 <= hour <= 12 or not 0 <= minute <= 59:
            return None
        hour = (hour % 12) + (12 if time_match.group(3).lower() == "p" else 0)
        local_date = f"{occurred.year:04d}-{_MONTH_NUMBER[month_name]:02d}-{day:02d}"
        starts_at = resolve_to_utc_iso8601(local_date, f"{hour:02d}:{minute:02d}:00", timezone)
    except ValueError:
        return None
    if starts_at is None:
        return None

    agent = _select_proposed_by_agent(catalog, job.organization_id, "operations_agent")
    if agent is None:
        return None
    counters["meeting"] += 1
    project = bool(re.search(r"\bproject\b", normalized, re.IGNORECASE))
    return ProposedActionOut(
        actionId=_action_id(job.job_id, "meeting", counters["meeting"]),
        actionType="SCHEDULE_MEETING",
        proposedByAgent=agent,
        payload={
            "platform": "GOOGLE_MEET" if job.source.type == "GOOGLE_MEET" else "ZOOM",
            "title": "Project review meeting" if project else "Meeting",
            "agenda": "Review project progress, completion status, and timeline." if project else "Discuss the meeting topics from the transcript.",
            "startsAt": starts_at,
            "timezone": timezone,
            "durationMinutes": 30,
            "invitees": [],
            "sendBot": True,
        },
        confidence=0.88,
        evidence=[],
    )


def _analysis_snapshot(result: RecordingAnalysisResult, overall_confidence: float | None) -> AnalysisSnapshotOut:
    return AnalysisSnapshotOut(
        summary=result.summary,
        overallConfidence=overall_confidence,
        sentimentAnalysis=SentimentAnalysisSnapshot(
            score=SentimentScoreOutV2(
                positive=result.sentiment_analysis.positive,
                neutral=result.sentiment_analysis.neutral,
                negative=result.sentiment_analysis.negative,
            )
        ),
        customerIntelligence=CustomerIntelligenceSnapshot(
            healthScore=result.customer_intelligence.health_score,
            riskLevel=result.customer_intelligence.risk_level.upper(),
        ),
        patternDetection=PatternDetectionSnapshot(
            valueProposition=result.pattern_detection.value_proposition,
            pricingObjection=result.pattern_detection.pricing_objection,
            budgetApproval=result.pattern_detection.budget_approval,
            marketTrends=result.pattern_detection.market_trends,
            followUpRequests=result.pattern_detection.follow_up_requests,
        ),
        classifiedSegments=[
            ClassifiedSegmentOut(
                # The LLM does not own backend-facing segment identifiers.  A
                # deterministic id keeps retries idempotent while ensuring the
                # Main Backend's classified-segment contract is always met.
                id=f"segment-{index:03d}",
                category=segment.category,
                text=segment.text,
                speaker=segment.speaker,
                startTimeSeconds=segment.start_time_seconds,
                endTimeSeconds=segment.end_time_seconds,
                confidence=segment.confidence,
            )
            for index, segment in enumerate(result.classified_segments, start=1)
        ],
    )


@router.post(
    "/jobs/analyze-source",
    response_model=SourceAnalysisJobResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_ai_service)],
    summary="Analyze inline call/meeting context and return approval-gated action proposals",
)
async def analyze_source_job(
    payload: SourceAnalysisJobRequest,
    registry=Depends(get_registry),
    memory=Depends(get_memory),
    llm_client=Depends(get_llm_client),
    catalog=Depends(get_agent_catalog),
) -> SourceAnalysisJobResponse:
    """Pure analysis: reads `context` inline and returns JSON only. This never calls
    back into the Main Backend - no job-event, proposal, or write callback is made."""
    transcript = payload.context.transcript.text
    if not transcript.strip():
        raise HTTPException(status_code=422, detail="The supplied context has no transcript text.")

    # Startup reconciliation is best-effort.  Do not make a source-analysis job
    # wait for the periodic retry when its catalog is empty: fetch the Main
    # Backend catalog now so this very request can use a real agent ObjectId.
    # This also self-heals a lost/empty JSON catalog after a restart.
    if catalog.get_any_active_agent(payload.organization_id) is None:
        try:
            await fetch_and_reconcile(catalog)
            catalog.ready = True
        except AgentCatalogError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Could not synchronize the agent catalog: {exc}",
            ) from exc
        if catalog.get_any_active_agent(payload.organization_id) is None:
            raise HTTPException(
                status_code=503,
                detail="The synchronized agent catalog contains no ACTIVE agent for this organization.",
            )

    organization = payload.context.organization
    meeting = payload.context.meeting
    participants = (meeting.participants if meeting else None) or []
    # Main Backend's resolved default interpretation timezone (requester's IANA
    # timezone, else organization's) takes priority; the organization's own
    # timezone is only a fallback for a request built before effectiveTimezone
    # existed. Never a hard-coded default.
    effective_timezone = payload.context.effective_timezone or (organization.timezone if organization else None)
    business_context = _as_prompt_context(organization.model_dump(by_alias=True, exclude_none=True)) if organization else ""

    analyzer = RecordingAnalyzer(registry, llm_client, memory)
    try:
        result = await analyzer.analyze(
            transcript,
            payload.source.type,
            RequestContext(payload.organization_id, "ai-service", str(uuid.uuid4())),
            participants=participants,
            occurred_at=payload.context.occurred_at,
            business_context=business_context,
            effective_timezone=effective_timezone,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    counters = {"task": 0, "meeting": 0}
    actions = [
        action
        for task in result.tasks
        if (action := _task_to_action(payload, task, counters, effective_timezone, catalog)) is not None
    ]
    if not any(action.action_type == "SCHEDULE_MEETING" for action in actions):
        fallback = _explicit_meeting_fallback(payload, transcript, counters, effective_timezone, catalog)
        if fallback is not None:
            actions.append(fallback)

    overall_confidence = result.overall_confidence
    if overall_confidence is None and actions:
        # Contract: "If omitted during rollout, Main Backend derives the mean
        # action confidence when actions exist" - do that ourselves so the field
        # is always meaningful when we can make it so.
        overall_confidence = sum(action.confidence for action in actions) / len(actions)

    return SourceAnalysisJobResponse(
        requestId=payload.job_id,
        source=payload.source,
        actions=actions,
        analysis=_analysis_snapshot(result, overall_confidence),
    )


def _build_refine_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": REFINE_TOOL_NAME,
            "description": (
                "Resolve pending clarification answers into action payload fields. Only fill in "
                "a field you can determine with certainty from the given answers; never invent a "
                "date, time, or timezone that was not actually stated."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "payload_updates": {
                        "type": "object",
                        "description": (
                            "Non-date/time fields to merge into the action payload (e.g. title, platform, "
                            "invitees). Never put startsAt/dueDate here - use date_time_resolution for those; "
                            "this service computes the actual UTC timestamp itself, since exact timezone/DST "
                            "arithmetic is not something you should compute."
                        ),
                    },
                    "date_time_resolution": {
                        "type": "object",
                        "description": "Only present if this answer resolves a date/time field. Give the pieces you actually read - never combine them into a final timestamp yourself.",
                        "properties": {
                            "field": {"type": "string", "description": "Which payload field this resolves, e.g. 'startsAt' or 'dueDate'."},
                            "local_date": {"type": "string", "description": "The local calendar date as YYYY-MM-DD, only if stated or unambiguously implied."},
                            "local_time": {"type": "string", "description": "The local wall-clock time as HH:MM or HH:MM:SS (24-hour), only if stated."},
                            "timezone": {
                                "type": "string",
                                "description": (
                                    "The IANA timezone name (e.g. 'Asia/Dhaka'), ONLY if one was explicitly stated in this "
                                    "answer or its question. Omit entirely otherwise - never guess or reuse one from memory; "
                                    "the caller falls back to the action's already-known timezone on its own."
                                ),
                            },
                        },
                        "additionalProperties": False,
                    },
                    "resolved": {
                        "type": "boolean",
                        "description": "True only if every previously missing required field for this action type is now filled (via payload_updates or date_time_resolution).",
                    },
                    "clarification_questions": {
                        "type": "array",
                        "description": "Remaining questions to ask if the action is not fully resolved yet.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "field": {"type": "string"},
                                "question": {"type": "string"},
                                "inputType": {"type": "string", "enum": ["text", "date", "time", "datetime", "choice", "number"]},
                                "required": {"type": "boolean"},
                            },
                            "required": ["id", "field", "question", "inputType", "required"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["payload_updates", "resolved", "clarification_questions"],
                "additionalProperties": False,
            },
        },
    }


_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "CREATE_TASK": ("title",),
    "SCHEDULE_MEETING": ("platform", "title", "startsAt", "timezone"),
}
_DATETIME_FIELDS = {"startsAt", "dueDate"}


async def _resolve_clarification(llm_client: LLMClient, proposal, clarification) -> tuple[dict[str, Any], bool, list[ClarificationQuestionOut]]:
    answers = {**proposal.clarification_answers, clarification.question_id: clarification.answer}
    system = (
        "You resolve outstanding clarification questions for a proposed "
        f"{proposal.action_type} action so it can be finalized. Never fabricate a date, "
        "time, or timezone the user did not actually state, and never compute a final UTC "
        "timestamp yourself - extract only the local date, local time, and an explicitly "
        "stated timezone as separate pieces; the caller converts them deterministically. "
        "Ask a follow-up question for anything still missing or ambiguous instead."
    )
    user_message = json.dumps(
        {
            "actionType": proposal.action_type,
            "currentPayload": proposal.payload,
            "outstandingQuestions": [q.model_dump(by_alias=True) for q in proposal.clarification_questions],
            "answers": answers,
        },
        ensure_ascii=False,
    )
    turn = await llm_client.complete(
        system=system,
        messages=[{"role": "user", "content": user_message}],
        tools=[_build_refine_tool_spec()],
        force_tool=REFINE_TOOL_NAME,
    )
    if not turn.tool_calls:
        raise HTTPException(status_code=502, detail="The model did not return a clarification resolution.")

    args = turn.tool_calls[0].arguments
    updates = dict(args.get("payload_updates") or {})
    # A date/time field is never trusted from payload_updates directly - the only
    # way one can end up in the merged payload is the deterministic conversion
    # below, so strip out anything the model tried to compute itself here.
    for field in _DATETIME_FIELDS:
        updates.pop(field, None)

    resolution = args.get("date_time_resolution") or {}
    target_field = resolution.get("field")
    if target_field in _DATETIME_FIELDS:
        # Precedence: an explicit timezone in *this* answer wins; otherwise fall
        # back to the timezone the action was already carrying (itself originally
        # resolved from context.effectiveTimezone when the action was proposed).
        # The organization timezone is never consulted here - refine is stateless
        # and never re-fetches it - so a caller with only that left must resend a
        # payload.timezone for this to resolve.
        timezone_name = resolution.get("timezone") or proposal.payload.get("timezone")
        resolved_at = resolve_to_utc_iso8601(resolution.get("local_date"), resolution.get("local_time"), timezone_name)
        if resolved_at:
            updates[target_field] = resolved_at
            if resolution.get("timezone"):
                updates["timezone"] = resolution["timezone"]

    merged_payload = {**proposal.payload, **{k: v for k, v in updates.items() if v is not None}}
    unresolved_invitees: list[str] = []
    if proposal.action_type == "SCHEDULE_MEETING":
        # These have safe defaults, so a missing value here should never block on a
        # clarification question - only fields with no sane default do that below.
        merged_payload.setdefault("durationMinutes", 30)
        merged_payload.setdefault("invitees", [])
        merged_payload.setdefault("sendBot", True)
        # An answer naming a person rather than giving their address must not turn
        # into an invitee: the backend only accepts email addresses here.
        merged_payload["invitees"], unresolved_invitees = _split_invitees(merged_payload["invitees"])

    required = _REQUIRED_FIELDS.get(proposal.action_type, ())
    still_missing = [field for field in required if not merged_payload.get(field)]

    follow_ups: list[ClarificationQuestionOut] = []
    for raw in args.get("clarification_questions") or []:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        try:
            follow_ups.append(ClarificationQuestionOut(**raw))
        except (TypeError, ValueError):
            continue  # malformed model output for one question shouldn't fail the whole request
    if still_missing and not follow_ups:
        # The model claimed resolution but a required field is still absent - ask
        # explicitly rather than silently finalizing an incomplete payload.
        follow_ups = [
            ClarificationQuestionOut(id=f"missing-{field}", field=field, question=f"What is the {field} for this {proposal.action_type.lower().replace('_', ' ')}?", inputType="text", required=True)
            for field in still_missing
        ]
    if unresolved_invitees and not any(q.field == "invitees" for q in follow_ups):
        follow_ups.append(
            ClarificationQuestionOut(
                id="meeting-invitee-emails",
                field="invitees",
                question=f"What are the email addresses for {', '.join(unresolved_invitees)}?",
                inputType="text",
                required=True,
            )
        )

    resolved = bool(args.get("resolved")) and not follow_ups and not still_missing
    return merged_payload, resolved, follow_ups


def _resolve_proposal_action_id(proposal) -> str:
    """Extract the exact original `actionId` - from `proposal.actionId` when sent,
    else parsed out of `proposal.proposalId` (`{requestId}:{actionId}`). Never
    guesses a `-001` sequence: that silently mis-targets the wrong action the
    moment a source produces more than one CREATE_TASK or SCHEDULE_MEETING."""
    if proposal.action_id:
        return proposal.action_id
    prefix = f"{proposal.request_id}:"
    if proposal.proposal_id and proposal.proposal_id.startswith(prefix) and len(proposal.proposal_id) > len(prefix):
        return proposal.proposal_id[len(prefix):]
    raise HTTPException(
        status_code=422,
        detail="Could not determine the original actionId: send proposal.actionId, or proposal.proposalId formatted as '{requestId}:{actionId}'.",
    )


@router.post(
    "/actions/refine",
    response_model=RefineActionResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_ai_service)],
    summary="Resolve a clarification answer into a proposal's action payload",
)
async def refine_action(
    payload: RefineActionRequest,
    llm_client=Depends(get_llm_client),
) -> RefineActionResponse:
    """Stateless: everything needed to resolve the answer must be present in this
    request's `proposal` (payload + accumulated clarificationAnswers). Preserves the
    original actionId/actionType and never calls back into the Main Backend."""
    proposal = payload.proposal
    action_id = _resolve_proposal_action_id(proposal)

    try:
        merged_payload, resolved, follow_ups = await _resolve_clarification(llm_client, proposal, payload.clarification)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    action = ProposedActionOut(
        actionId=action_id,
        actionType=proposal.action_type,
        proposedByAgent=proposal.proposed_by_agent,
        payload=merged_payload,
        confidence=0.91 if resolved else 0.5,
        evidence=[],
        clarificationQuestions=follow_ups or None,
    )
    return RefineActionResponse(action=action)


@router.post(
    "/agents/events",
    response_model=AgentEventResponse,
    dependencies=[Depends(require_ai_service)],
    summary="Apply one incremental Main Backend agent catalog upsert/disable/activate event",
)
async def agent_catalog_event(
    payload: AgentEventRequest,
    catalog=Depends(get_agent_catalog),
) -> AgentEventResponse:
    """Contract §0.2. Always idempotent: a retried `eventId`, or an event whose
    agent `version` is not newer than what's already applied, is accepted with no
    change - Main Backend must always be able to safely retry delivery. This never
    creates a brand-new agent identity anywhere but through this catalog sync path,
    and a `DISABLED` agent stays in the catalog for identity/history but is
    excluded from every future `proposedByAgent` selection."""
    entry = AgentCatalogEntry(
        id=payload.agent.id,
        organization_id=payload.organization_id,
        name=payload.agent.name,
        type=payload.agent.type,
        status=payload.agent.status,
        version=payload.agent.version,
        image_url=payload.agent.image_url,
        updated_at=payload.occurred_at,
    )
    catalog.apply_event(payload.event_id, entry)
    return AgentEventResponse(eventId=payload.event_id, accepted=True)


@router.post(
    "/actions/execution-results",
    dependencies=[Depends(require_ai_service)],
    summary="Optional: accept execution-result feedback for a previously proposed action",
)
async def record_execution_result(payload: ExecutionResultRequest) -> dict[str, Any]:
    """Not yet called by Main Backend. This MVP has no execution-result store; the AI
    service only acknowledges receipt so the route contract is stable in advance."""
    return {"received": True, "requestId": payload.request_id, "actionId": payload.action_id}


@router.post(
    "/chief-of-staff/reply",
    response_model=MessageReplyJobOut,
    dependencies=[Depends(require_ai_service)],
    summary="Generate and persist a reply for a backend-owned chat message",
)
async def reply_to_message(
    payload: MessageReplyJobRequest,
    orchestrator=Depends(get_orchestrator),
) -> MessageReplyJobOut:
    """The chat UI posts messages to the backend; this worker only receives IDs.

    The response is written through `/ai-messages/responses`, so the backend
    remains the conversation source of truth.  Tool use is read-only here:
    proposed work must go through the AI Actions approval flow, not direct
    task/calendar/provider execution.
    """
    gateway = _gateway()
    run_id = payload.run_id or f"chat-{payload.message_id}"
    response_id = payload.response_id or f"{run_id}-response"
    try:
        await gateway.report_agent_run(
            payload.organization_id,
            _run_event(payload.organization_id, run_id, "RUNNING", 10, "Reading message context.", source={"type": "USER_MESSAGE", "id": payload.message_id}),
        )
        context = await gateway.message_context(payload.organization_id, payload.message_id, payload.history_limit)
        content, conversation_id = _message_text(context, payload.message_id)
        result = await orchestrator.handle_user_input(
            content,
            RequestContext(payload.organization_id, "ai-service", run_id, read_only_only=True),
        )
        stored = await gateway.store_message_response(
            payload.organization_id,
            {
                "organizationId": payload.organization_id,
                "responseId": response_id,
                "conversationId": conversation_id,
                "sourceMessageId": payload.message_id,
                "runId": run_id,
                "agent": {"id": "strategy-agent", "name": "Strategy Agent"},
                "content": result.summary,
            },
        )
        await gateway.report_agent_run(
            payload.organization_id,
            _run_event(payload.organization_id, run_id, "COMPLETED", 100, "Reply stored.", source={"type": "USER_MESSAGE", "id": payload.message_id}),
        )
    except HTTPException:
        raise
    except (AIGatewayError, RuntimeError) as exc:
        try:
            await gateway.report_agent_run(
                payload.organization_id,
                _run_event(payload.organization_id, run_id, "FAILED", 100, str(exc), source={"type": "USER_MESSAGE", "id": payload.message_id}),
            )
        except AIGatewayError:
            pass
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return MessageReplyJobOut(
        response_id=response_id, run_id=run_id, content=result.summary,
        agent=AIAgentRef(id="strategy-agent", name="Strategy Agent"), backend_result=stored,
    )


@router.post(
    "/chief-of-staff/briefings",
    response_model=ExecutiveBriefingJobOut,
    dependencies=[Depends(require_ai_service)],
    summary="Generate and store a UI-ready executive briefing",
)
async def create_executive_briefing(
    payload: ExecutiveBriefingJobRequest,
    registry=Depends(get_registry),
    memory=Depends(get_memory),
    llm_client=Depends(get_llm_client),
) -> ExecutiveBriefingJobOut:
    gateway = _gateway()
    run_id = payload.run_id or f"briefing-{payload.briefing_id}"
    try:
        await gateway.report_agent_run(payload.organization_id, _run_event(payload.organization_id, run_id, "RUNNING", 10, "Generating executive briefing."))
        briefing = await generate_daily_briefing(payload.organization_id, registry, memory, llm_client)
        sections = [
            {"key": "executive_summary", "title": "Executive Summary", "order": 1, "summary": briefing.summary, "items": [], "metrics": []},
            {"key": "highlights", "title": "Key Updates", "order": 2, "summary": "", "items": [{"title": item["text"], "category": item["category"]} for item in briefing.highlights], "metrics": []},
            {"key": "recommendations", "title": "Recommended Actions", "order": 3, "summary": "", "items": [{"title": item["text"]} for item in briefing.recommendations], "metrics": briefing.metrics},
        ]
        backend_result = await gateway.submit_briefing(payload.organization_id, {
            "schemaVersion": "1.0", "organizationId": payload.organization_id, "briefingId": payload.briefing_id,
            "type": payload.type, "status": "READY", "periodStart": payload.period_start, "periodEnd": payload.period_end,
            "generatedByAgent": {"id": "strategy-agent", "name": "Strategy Agent"},
            "executiveSummary": briefing.summary, "sections": sections, "evidence": [], "confidence": 0.8,
        })
        # These are AI-derived operating signals. Source-system facts (CRM,
        # calendar, finance) remain owned and posted by their integrations.
        await gateway.submit_metrics(payload.organization_id, [
            {
                "metricId": f"{payload.briefing_id}-metric-{index}", "domain": "ROI",
                "key": str(metric["label"]).lower().replace(" ", "_"), "label": metric["label"],
                "value": metric["value"], "unit": "count", "origin": "AI_DERIVED",
                "sourceType": "EXECUTIVE_BRIEFING", "sourceId": payload.briefing_id,
                "periodStart": payload.period_start, "periodEnd": payload.period_end, "confidence": 0.8,
                "generatedByAgent": {"id": "strategy-agent", "name": "Strategy Agent"}, "dimensions": {},
            }
            for index, metric in enumerate(briefing.metrics, start=1)
        ])
        await gateway.report_agent_run(payload.organization_id, _run_event(payload.organization_id, run_id, "COMPLETED", 100, "Executive briefing stored."))
    except (AIGatewayError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ExecutiveBriefingJobOut(briefing_id=payload.briefing_id, backend_result=backend_result)


@router.post("/agents/{agent_id}/heartbeat", dependencies=[Depends(require_ai_service)], summary="Forward an AI agent heartbeat to the backend")
async def heartbeat(agent_id: str, payload: AgentHeartbeatRequest) -> dict[str, Any]:
    try:
        return await _gateway().heartbeat(payload.organization_id, agent_id, payload.model_dump(by_alias=True, exclude_none=True))
    except AIGatewayError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/jobs/{job_id}/events", dependencies=[Depends(require_ai_service)], summary="Forward a validated AI job event to the backend")
async def job_event(job_id: str, payload: JobEventRequest) -> dict[str, Any]:
    try:
        return await _gateway().report_job_event(payload.organization_id, job_id, payload.model_dump(by_alias=True))
    except AIGatewayError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
