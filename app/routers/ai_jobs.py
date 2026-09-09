from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from src.ai_gateway import AIGatewayError, BackendAIGateway
from src.briefing import generate_daily_briefing
from src.call_analysis import RecordingAnalyzer, RecordingAnalysisResult
from src.types import RequestContext

from ..auth import require_ai_service
from ..deps import get_llm_client, get_memory, get_registry
from ..deps import get_orchestrator
from ..schemas import (
    AISourceRef,
    AIAgentRef,
    AgentHeartbeatRequest,
    CustomerIntelligenceOut,
    ExecutiveBriefingJobOut,
    ExecutiveBriefingJobRequest,
    ExtractedTaskOut,
    JobEventRequest,
    MessageReplyJobOut,
    MessageReplyJobRequest,
    PatternDetectionOut,
    ProposalSubmissionOut,
    RecordingAnalysisResponse,
    SentimentAnalysisOut,
    SentimentScoreOut,
    SourceAnalysisJobRequest,
    SourceAnalysisJobResponse,
)

router = APIRouter(prefix="/api/v1/ai", tags=["ai gateway"])


def _gateway() -> BackendAIGateway:
    return BackendAIGateway()


def _as_prompt_context(context: dict[str, Any]) -> str:
    """Provide bounded business metadata to the model without forwarding URLs/secrets."""
    safe = {key: value for key, value in context.items() if key not in {"audio", "credentials", "tokens", "accessToken"}}
    return json.dumps(safe, ensure_ascii=False, default=str)[:12_000]


def _analysis_response(result: RecordingAnalysisResult) -> RecordingAnalysisResponse:
    return RecordingAnalysisResponse(
        request_id=result.request_id,
        agents=result.agents,
        tasks=[
            ExtractedTaskOut(
                name=task.name,
                type=task.type,
                agent_name=task.agent_name,
                tool_name=task.tool_name,
                required_body=task.required_body,
                risk_level=task.risk_level,
            )
            for task in result.tasks
        ],
        sentiment_analysis=SentimentAnalysisOut(
            score=SentimentScoreOut(
                positive=result.sentiment_analysis.positive,
                neutral=result.sentiment_analysis.neutral,
                negative=result.sentiment_analysis.negative,
            )
        ),
        customer_intelligence=CustomerIntelligenceOut(
            health_score=result.customer_intelligence.health_score,
            risk_level=result.customer_intelligence.risk_level,
        ),
        pattern_detection=PatternDetectionOut(
            value_proposition=result.pattern_detection.value_proposition,
            pricing_objection=result.pattern_detection.pricing_objection,
            budget_approval=result.pattern_detection.budget_approval,
            market_trends=result.pattern_detection.market_trends,
            follow_up_requests=result.pattern_detection.follow_up_requests,
        ),
    )


def _duration_minutes(start: str, end: str) -> int | None:
    try:
        start_at = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end_at = datetime.fromisoformat(end.replace("Z", "+00:00"))
        minutes = round((end_at - start_at).total_seconds() / 60)
        return minutes if minutes > 0 else None
    except (TypeError, ValueError):
        return None


def _proposal_id(job_id: str, number: int) -> str:
    # Retrying a job produces the exact same idempotency key/proposal id.
    return re.sub(r"[^a-zA-Z0-9._-]", "-", f"{job_id}-proposal-{number}")[:200]


def _event(payload: SourceAnalysisJobRequest, status: str, progress: int, summary: str) -> dict[str, Any]:
    return {
        "schemaVersion": payload.schema_version,
        "organizationId": payload.organization_id,
        "agentId": payload.agent.id,
        "sourceType": payload.source.type,
        "sourceId": payload.source.id,
        "status": status,
        "progress": progress,
        "summary": summary,
        "generatedAt": datetime.now().astimezone().isoformat(),
    }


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


def _task_to_proposal(job: SourceAnalysisJobRequest, task: Any, number: int, timezone: str | None) -> dict[str, Any] | None:
    body = task.required_body
    action_type: str
    payload: dict[str, Any]
    if task.tool_name == "tasks.create_task":
        action_type = "CREATE_TASK"
        payload = {
            "title": body["title"],
            "description": body.get("description"),
            "dueDate": body.get("due_date"),
            "priority": "HIGH" if task.risk_level in {"high", "critical"} else "MEDIUM",
        }
    elif task.tool_name == "calendar.create_event":
        # A meeting platform can only be inferred for actual Zoom/Meet sources.
        platform = {"ZOOM_MEETING": "ZOOM", "GOOGLE_MEET": "GOOGLE_MEET"}.get(job.source.type)
        duration = _duration_minutes(body.get("start_time", ""), body.get("end_time", ""))
        if not platform or not duration:
            return None
        action_type = "SCHEDULE_MEETING"
        payload = {
            "platform": platform,
            "title": body["title"],
            "agenda": body.get("description"),
            "startsAt": body["start_time"],
            "durationMinutes": duration,
            "timezone": body.get("timezone") or timezone or "UTC",
            "invitees": body.get("attendees", []),
            "reminderMinutesBeforeStart": body.get("reminder_minutes_before_start"),
        }
    else:
        # CRM, email, support and reminder operations are deliberately never
        # translated: this integration only supports approval-gated task/meeting proposals.
        return None

    return {
        "schemaVersion": job.schema_version,
        "organizationId": job.organization_id,
        "proposalId": _proposal_id(job.job_id, number),
        "actionType": action_type,
        "proposedByAgent": {"id": job.agent.id, "name": job.agent.name},
        "source": {"type": job.source.type, "id": job.source.id},
        "payload": {key: value for key, value in payload.items() if value is not None},
        "confidence": 0.8,
        "evidence": [],
    }


@router.post(
    "/jobs/analyze-source",
    response_model=SourceAnalysisJobResponse,
    dependencies=[Depends(require_ai_service)],
    summary="Analyze a backend-owned call or meeting and submit approval-gated proposals",
)
async def analyze_source_job(
    payload: SourceAnalysisJobRequest,
    registry=Depends(get_registry),
    memory=Depends(get_memory),
    llm_client=Depends(get_llm_client),
) -> SourceAnalysisJobResponse:
    gateway = _gateway()
    try:
        await gateway.report_job_event(
            payload.organization_id,
            payload.job_id,
            _event(payload, "RUNNING", 5, "Fetching approved AI context."),
        )
        source_context, organization_context = await gateway.source_context(
            payload.organization_id, payload.source.type, payload.source.id
        ), await gateway.organization_context(payload.organization_id)
        transcript = (source_context.get("transcript") or {}).get("text")
        if not isinstance(transcript, str) or not transcript.strip():
            raise HTTPException(status_code=422, detail="The backend source context has no completed transcript.")

        participants = [item.get("name") for item in source_context.get("participants", []) if isinstance(item, dict) and item.get("name")]
        analyzer = RecordingAnalyzer(registry, llm_client, memory)
        result = await analyzer.analyze(
            transcript,
            payload.source.type,
            RequestContext(payload.organization_id, "ai-service", str(uuid.uuid4())),
            participants=participants,
            occurred_at=source_context.get("startedAt"),
            business_context=_as_prompt_context(organization_context),
        )
        submitted: list[ProposalSubmissionOut] = []
        timezone = organization_context.get("timezone") if isinstance(organization_context.get("timezone"), str) else None
        for number, task in enumerate(result.tasks, start=1):
            proposal = _task_to_proposal(payload, task, number, timezone)
            if proposal is None:
                continue
            backend_result = await gateway.submit_proposal(payload.organization_id, proposal)
            submitted.append(ProposalSubmissionOut(proposal_id=proposal["proposalId"], action_type=proposal["actionType"], backend_result=backend_result))
        await gateway.report_job_event(
            payload.organization_id,
            payload.job_id,
            _event(payload, "COMPLETED", 100, f"Submitted {len(submitted)} approval-gated proposal(s)."),
        )
    except HTTPException:
        raise
    except (AIGatewayError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return SourceAnalysisJobResponse(
        job_id=payload.job_id,
        organization_id=payload.organization_id,
        source=AISourceRef(type=payload.source.type, id=payload.source.id),
        analysis=_analysis_response(result),
        submitted_proposals=submitted,
    )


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
