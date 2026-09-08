from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from src.ai_gateway import AIGatewayError, BackendAIGateway
from src.call_analysis import RecordingAnalyzer, RecordingAnalysisResult
from src.types import RequestContext

from ..auth import require_ai_service
from ..deps import get_llm_client, get_memory, get_registry
from ..schemas import (
    AISourceRef,
    AgentHeartbeatRequest,
    CustomerIntelligenceOut,
    ExtractedTaskOut,
    JobEventRequest,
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
