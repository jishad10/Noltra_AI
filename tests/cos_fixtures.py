"""Synthetic fixtures for the AI Chief of Staff contract (chat replies + executive
briefings). All ids are synthetic test ids, not deployed Main Backend records.

These fixtures are shared by the tests and by `scripts/render_handoff_examples.py`,
which renders the JSON examples in AI_BACKEND_IMPLEMENTATION_HANDOFF_FOR_MAIN_BACKEND.md.
"""

from __future__ import annotations

import copy

from src.agent_catalog import AgentCatalogEntry
from src.llm import LLMTurn

from .fakes import tool_call

LAYLA_ID = "66cc9bdfa847ea856c7b41a1"
LAYLA = {"id": LAYLA_ID, "name": "Layla", "type": "CHIEF_OF_STAFF"}
LAYLA_ENTRY = AgentCatalogEntry(id=LAYLA_ID, organization_id=None, name="Layla", type="CHIEF_OF_STAFF", status="ACTIVE", version=3)
ORG_ID = "66cc9bdfa847ea856c7b41b0"
CONVERSATION_ID = "66cc9bdfa847ea856c7b41c0"
REQUESTER_ID = "66cc9bdfa847ea856c7b41d5"


# ---------------------------------------------------------------------------
# analyze-source: USER_MESSAGE
# ---------------------------------------------------------------------------


def message_job(message_id: str, content: str, *, occurred_at: str = "2026-09-18T06:00:00.000Z", attachments: list | None = None, **context) -> dict:
    job_id = f"source-user_message-{message_id}"
    return {
        "schemaVersion": "1.0",
        "jobId": job_id,
        "idempotencyKey": job_id,
        "organizationId": ORG_ID,
        "source": {"type": "USER_MESSAGE", "id": message_id},
        "context": {
            "organizationId": ORG_ID,
            "source": {"type": "USER_MESSAGE", "id": message_id},
            "occurredAt": occurred_at,
            "organization": {"organizationId": ORG_ID, "name": "Example Ltd.", "timezone": "Asia/Dhaka"},
            "requester": {"userId": REQUESTER_ID, "name": "Rifat Hossain", "timezone": "Asia/Dhaka"},
            "effectiveTimezone": "Asia/Dhaka",
            "conversationId": CONVERSATION_ID,
            "latestMessageId": message_id,
            "message": {
                "id": message_id,
                "senderType": "USER",
                "senderId": REQUESTER_ID,
                "type": "TEXT",
                "content": content,
                "processingStatus": "PENDING",
                "createdAt": occurred_at,
            },
            "conversation": {"id": CONVERSATION_ID, "title": "New Chat", "totalMessageCount": 1, "history": []},
            "attachments": attachments or [],
            "pendingProposals": [],
            **context,
        },
        "generatedAt": occurred_at,
    }


ACTIONABLE_MESSAGE_ID = "66cc9bdfa847ea856c7b41d4"
ACTIONABLE_TEXT = (
    "Create a task to send the quotation, and arrange a Google Meet with Hassan tomorrow. "
    "I haven't chosen the meeting time, and I don't have his email."
)
CHAT_MESSAGE_ID = "66cc9bdfa847ea856c7b41d6"
CHAT_TEXT = "Thanks! How is our sales pipeline looking this week?"


def actionable_job() -> dict:
    return message_job(ACTIONABLE_MESSAGE_ID, ACTIONABLE_TEXT)


def chat_job() -> dict:
    return message_job(CHAT_MESSAGE_ID, CHAT_TEXT)


def analysis_turn(**args) -> LLMTurn:
    return LLMTurn(content=None, tool_calls=[tool_call("submit_source_analysis", args)])


def actionable_turn() -> LLMTurn:
    """What the model returns for ACTIONABLE_TEXT. The meeting date is the local
    date for "tomorrow"; no time and no email are invented."""
    return analysis_turn(
        actions=[
            {
                "action_type": "CREATE_TASK",
                "agent_type": "CHIEF_OF_STAFF",
                "title": "Send the quotation",
                "confidence": 0.91,
                "evidence": ["Create a task to send the quotation"],
            },
            {
                "action_type": "SCHEDULE_MEETING",
                "agent_type": "CHIEF_OF_STAFF",
                "title": "Google Meet with Hassan",
                "platform": "GOOGLE_MEET",
                "start": {"local_date": "2026-09-19"},
                "invitees_without_email": ["Hassan"],
                "confidence": 0.86,
                "evidence": ["arrange a Google Meet with Hassan tomorrow"],
            },
        ],
        summary="The user requested a quotation task and a Google Meet with Hassan. The meeting time and Hassan's email are missing.",
        overall_confidence=0.885,
        sentiment={"positive": 0, "neutral": 100, "negative": 0},
        customer_health_score=50,
        customer_risk_level="UNKNOWN",
        pattern_detection={},
        classified_segments=[
            {"category": "ACTION_ITEM", "text": "Create a task to send the quotation", "confidence": 0.91},
            {"category": "ACTION_ITEM", "text": "arrange a Google Meet with Hassan tomorrow", "confidence": 0.86},
        ],
        assistant_reply="Happy to help with the quotation and the call with Hassan.",
    )


def chat_turn() -> LLMTurn:
    """A question needing CRM/sales data that the request does not contain. The model
    claims 72/100 health with UNKNOWN risk; the service must neutralize that to 50."""
    return analysis_turn(
        actions=[],
        summary="The user asked about the sales pipeline. No sales or CRM data was supplied with the message.",
        overall_confidence=0.9,
        sentiment={"positive": 20, "neutral": 80, "negative": 0},
        customer_health_score=72,
        customer_risk_level="UNKNOWN",
        pattern_detection={},
        classified_segments=[],
        assistant_reply=(
            "I can't report on your sales pipeline yet: no CRM or sales records were included with this message, "
            "so I don't have deal values, stages, or this week's movement. If you paste the figures or once pipeline "
            "data is shared with me, I can summarize it and flag deals that need attention."
        ),
    )


# ---------------------------------------------------------------------------
# refine (the meeting proposed from ACTIONABLE_TEXT)
# ---------------------------------------------------------------------------

MEETING_TIME_Q = {"id": "meeting-start-time", "field": "startsAt", "question": "What time on September 19, 2026 should the meeting start?", "inputType": "datetime", "required": True}
HASSAN_EMAIL_Q = {"id": "invitee-email-hassan", "field": "invitees", "question": "What email address should be used to invite Hassan?", "inputType": "email", "required": True}


def refine_request(answer: str = "2026-09-19T15:00:00+06:00") -> dict:
    request_id = f"source-user_message-{ACTIONABLE_MESSAGE_ID}"
    return {
        "requestId": request_id,
        "proposal": {
            "id": "66ee9bdfa847ea856c7b41d3",
            "schemaVersion": "1.0",
            "proposalId": f"{request_id}:meeting-001",
            "requestId": request_id,
            "actionType": "SCHEDULE_MEETING",
            "proposedByAgent": dict(LAYLA),
            "source": {"type": "USER_MESSAGE", "id": ACTIONABLE_MESSAGE_ID},
            "payload": {"platform": "GOOGLE_MEET", "title": "Google Meet with Hassan", "durationMinutes": 30, "timezone": "Asia/Dhaka", "sendBot": True},
            "evidence": [{"text": "arrange a Google Meet with Hassan tomorrow"}],
            "clarificationQuestions": [dict(MEETING_TIME_Q), dict(HASSAN_EMAIL_Q)],
            "clarificationAnswers": {"meeting-start-time": answer},
            "revision": 1,
            "status": "ANALYZING",
        },
        "clarification": {"questionId": "meeting-start-time", "answer": answer},
    }


# ---------------------------------------------------------------------------
# briefings
# ---------------------------------------------------------------------------

TODAY_PERIOD = {"start": "2026-09-17T18:00:00.000Z", "end": "2026-09-18T18:00:00.000Z", "timezone": "Asia/Dhaka"}
WEEK_PERIOD = {"start": "2026-09-13T18:00:00.000Z", "end": "2026-09-20T18:00:00.000Z", "timezone": "Asia/Dhaka"}

PENDING_PROPOSAL_ID = "66ee9bdfa847ea856c7b41d2"
CLARIFY_PROPOSAL_ID = "66ee9bdfa847ea856c7b41d3"
FAILED_PROPOSAL_ID = "66ee9bdfa847ea856c7b41d5"
EXECUTED_PROPOSAL_ID = "66ee9bdfa847ea856c7b41d6"


def _fact(fact_id: str, source_type: str, source_id: str, captured_at: str, data: dict) -> dict:
    return {"id": fact_id, "sourceType": source_type, "sourceId": source_id, "capturedAt": captured_at, "data": data}


ALL_FACTS = {
    "tasks": {
        "availability": "AVAILABLE",
        "items": [
            _fact("task-fact-1", "TASK", "66dd9bdfa847ea856c7b4101", "2026-09-18T05:30:00.000Z", {
                "title": "Review quotation for Acme", "status": "TODO", "priority": "HIGH",
                "dueDate": "2026-09-18T11:00:00.000Z", "assigneeName": "Rifat Hossain",
            }),
            _fact("task-fact-2", "TASK", "66dd9bdfa847ea856c7b4102", "2026-09-18T05:30:00.000Z", {
                "title": "Prepare vendor contract renewal", "status": "IN_PROGRESS", "priority": "MEDIUM",
                "dueDate": "2026-09-16T12:00:00.000Z", "assigneeName": "Nadia Rahman",
            }),
            _fact("task-fact-3", "TASK", "66dd9bdfa847ea856c7b4103", "2026-09-18T05:30:00.000Z", {
                "title": "Publish September newsletter", "status": "DONE", "priority": "LOW",
                "dueDate": "2026-09-17T12:00:00.000Z", "completedAt": "2026-09-17T20:15:00.000Z", "assigneeName": "Nadia Rahman",
            }),
            _fact("task-fact-4", "TASK", "66dd9bdfa847ea856c7b4104", "2026-09-18T05:30:00.000Z", {
                "title": "Draft Q4 hiring plan", "status": "BLOCKED", "priority": "HIGH",
                "dueDate": "2026-09-19T10:00:00.000Z", "blockedReason": "Waiting for budget approval", "assigneeName": "Rifat Hossain",
            }),
        ],
    },
    "meetings": {
        "availability": "AVAILABLE",
        "items": [
            _fact("meeting-fact-1", "MEETING", "66dd9bdfa847ea856c7b4201", "2026-09-18T05:30:00.000Z", {
                "title": "Weekly sync with Acme", "status": "SCHEDULED", "platform": "GOOGLE_MEET",
                "startsAt": "2026-09-18T08:00:00.000Z", "durationMinutes": 30,
            }),
        ],
    },
    "actionProposals": {
        "availability": "AVAILABLE",
        "items": [
            _fact("proposal-fact-1", "AI_ACTION_PROPOSAL", PENDING_PROPOSAL_ID, "2026-09-18T05:45:00.000Z", {
                "title": "Project meeting with Hassan", "actionType": "SCHEDULE_MEETING", "status": "PENDING",
                "updatedAt": "2026-09-18T04:00:00.000Z",
            }),
            _fact("proposal-fact-2", "AI_ACTION_PROPOSAL", CLARIFY_PROPOSAL_ID, "2026-09-18T05:45:00.000Z", {
                "title": "Google Meet with Hassan", "actionType": "SCHEDULE_MEETING", "status": "NEEDS_CLARIFICATION",
                "clarificationQuestions": [{"id": "invitee-email-hassan", "question": "What email address should be used to invite Hassan?"}],
            }),
            _fact("proposal-fact-3", "AI_ACTION_PROPOSAL", FAILED_PROPOSAL_ID, "2026-09-18T05:45:00.000Z", {
                "title": "Send the quotation", "actionType": "CREATE_TASK", "status": "FAILED",
                "error": "The assignee is no longer a member of this organization.", "updatedAt": "2026-09-17T22:10:00.000Z",
            }),
            _fact("proposal-fact-4", "AI_ACTION_PROPOSAL", EXECUTED_PROPOSAL_ID, "2026-09-18T05:45:00.000Z", {
                "title": "Kickoff call with Acme", "actionType": "SCHEDULE_MEETING", "status": "EXECUTED",
                "executedAt": "2026-09-16T09:30:00.000Z",
            }),
        ],
    },
    "sourceAnalyses": {
        "availability": "PARTIAL",
        "items": [
            _fact("analysis-fact-1", "SOURCE_ANALYSIS", "6aa8cd0bfbd336c941c82f89", "2026-09-17T19:05:00.000Z", {
                "title": "Google Meet with Acme", "sourceType": "GOOGLE_MEET",
                "summary": "Acme raised pricing concerns about the renewal.",
                "riskLevel": "HIGH", "healthScore": 42, "analyzedAt": "2026-09-17T19:00:00.000Z",
            }),
        ],
    },
    "agentActivity": {"availability": "UNAVAILABLE", "items": []},
    "sales": {
        "availability": "AVAILABLE",
        "items": [
            _fact("sales-fact-1", "DERIVED_AGGREGATE", "agg-open-pipeline-2026-09-18", "2026-09-18T05:00:00.000Z", {
                "title": "Open pipeline value", "metricKey": "open_pipeline_value", "value": 48000, "unit": "CURRENCY_USD",
                "derivation": "Sum of the amount of 6 open CRM opportunities (sales-opportunity records) at 2026-09-18T05:00Z.",
            }),
            _fact("sales-fact-2", "PLATFORM_SUBSCRIPTION", "sub-66cc9bdfa847ea856c7b41b0", "2026-09-18T05:00:00.000Z", {
                "title": "Noltra subscription MRR", "value": 99, "unit": "CURRENCY_USD", "scope": "PLATFORM",
            }),
        ],
    },
    "customers": {"availability": "UNAVAILABLE", "items": []},
    "support": {"availability": "UNAVAILABLE", "items": []},
    "finance": {"availability": "UNAVAILABLE", "items": []},
    "vendors": {"availability": "UNAVAILABLE", "items": []},
    "marketing": {
        "availability": "PARTIAL",
        "items": [
            _fact("marketing-fact-1", "MARKETING_METRIC", "66dd9bdfa847ea856c7b4301", "2026-09-18T05:00:00.000Z", {
                "title": "September newsletter open rate", "value": 38.5, "unit": "PERCENT", "campaign": "September newsletter",
            }),
        ],
    },
    "productDesign": {
        "availability": "PARTIAL",
        "items": [
            _fact("design-fact-1", "DESIGN_ITEM", "66dd9bdfa847ea856c7b4401", "2026-09-18T05:00:00.000Z", {
                "title": "Pricing page redesign", "status": "IN_REVIEW", "description": "Awaiting CEO feedback on the second draft.",
            }),
        ],
    },
    "roi": {"availability": "UNAVAILABLE", "items": []},
    "aiQuality": {"availability": "UNAVAILABLE", "items": []},
    "strategicNotes": {
        "availability": "AVAILABLE",
        "items": [
            _fact("note-fact-1", "STRATEGIC_NOTE", "66dd9bdfa847ea856c7b4501", "2026-09-18T05:00:00.000Z", {
                "title": "Prioritize the Acme renewal", "kind": "STRATEGIC_SHIFT",
                "text": "Focus the team on retaining Acme before starting new outreach.",
            }),
        ],
    },
}


def briefing_request(briefing_type: str = "TODAY", *, period: dict | None = None, facts: dict | None = None, scope_hash: str = "scope-owner-all", key_suffix: str = "") -> dict:
    period = period or (WEEK_PERIOD if briefing_type == "WEEKLY_REVIEW" else TODAY_PERIOD)
    slug = briefing_type.lower().replace("_", "-")
    job_id = f"briefing-{ORG_ID}-{scope_hash}-{slug}-{period['start'][:10]}"
    return {
        "schemaVersion": "1.0",
        "jobId": job_id,
        "idempotencyKey": f"{job_id}{key_suffix}",
        "organizationId": ORG_ID,
        "briefingType": briefing_type,
        "period": dict(period),
        "requester": {"userId": REQUESTER_ID, "name": "Rifat Hossain", "language": "en", "scopeHash": scope_hash},
        "organization": {"name": "Example Ltd.", "industry": "Software"},
        "agents": [{"id": LAYLA_ID, "name": "Layla", "type": "CHIEF_OF_STAFF", "status": "ACTIVE"}],
        "facts": copy.deepcopy(ALL_FACTS if facts is None else facts),
        "generatedAt": "2026-09-18T06:00:00.000Z",
    }


def narrative_turn(**args) -> LLMTurn:
    return LLMTurn(content=None, tool_calls=[tool_call("submit_briefing_narrative", args)])


def today_narrative_turn() -> LLMTurn:
    """A narrative a model could return for the TODAY fixture, including one grounded
    recommendation and one recommendation citing an invented fact (which is dropped)."""
    return narrative_turn(
        summary=(
            "Today centers on the Acme quotation due at 17:00 Dhaka time and one overdue vendor contract task. "
            "One meeting proposal awaits your approval and one failed task proposal needs a retry or rejection. "
            "Finance, vendor, customer, and support data were not supplied."
        ),
        trajectory="UNKNOWN",
        sections=[
            {"id": "primary_focus", "summary": "Finish the Acme quotation review before it is due, then unblock the overdue vendor contract renewal."},
            {"id": "client_health", "summary": "The only customer signal is one Acme meeting that flagged pricing concerns."},
        ],
        recommendations=[
            {
                "section_id": "primary_focus",
                "label": "Confirm the Acme pricing position before the weekly sync",
                "detail": "The Acme meeting flagged pricing concerns and the quotation review is due today.",
                "severity": "HIGH",
                "source_refs": ["task-fact-1", "meeting-fact-1"],
            },
            {
                "section_id": "financial_pulse",
                "label": "Cash runway is 14 months",
                "source_refs": ["finance-fact-invented"],
            },
        ],
    )
