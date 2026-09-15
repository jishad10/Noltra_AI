from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from src.action_refinement import refine_action as refine_proposal_action
from src.agent_catalog import AgentCatalogEntry, AgentCatalogError, AgentCatalogStore, fetch_and_reconcile
from src.ai_gateway import AIGatewayError, BackendAIGateway
from src.briefing import generate_daily_briefing
from src.source_analysis import analyze_source
from src.types import RequestContext

from ..auth import require_ai_service, require_service_secret
from ..deps import get_agent_catalog, get_analysis_cache, get_llm_client, get_memory, get_orchestrator, get_registry
from ..schemas import (
    AgentEventRequest,
    AgentEventResponse,
    AIAgentRef,
    AgentHeartbeatRequest,
    ExecutionResultRequest,
    ExecutiveBriefingJobOut,
    ExecutiveBriefingJobRequest,
    JobEventRequest,
    MessageReplyJobOut,
    MessageReplyJobRequest,
    RefineActionRequest,
    RefineActionResponse,
    SourceAnalysisJobRequest,
    SourceAnalysisJobResponse,
)

router = APIRouter(prefix="/api/v1", tags=["ai gateway"])

_catalog_sync_lock = asyncio.Lock()


# ---------------------------------------------------------------------------
# Main Backend -> AI Backend integration contract
# ---------------------------------------------------------------------------


async def _ensure_catalog_ready(catalog: AgentCatalogStore, organization_id: str) -> None:
    """Contract §5.1: never answer with `actions: []` just because the catalog was
    never synchronized. Sync inline when needed; otherwise a retryable 503."""
    if catalog.ready and catalog.get_any_active_agent(organization_id) is not None:
        return
    async with _catalog_sync_lock:
        if not (catalog.ready and catalog.get_any_active_agent(organization_id) is not None):
            try:
                await fetch_and_reconcile(catalog)
            except AgentCatalogError as exc:
                raise HTTPException(status_code=503, detail=f"Could not synchronize the agent catalog: {exc}") from exc
    if catalog.get_any_active_agent(organization_id) is None:
        raise HTTPException(status_code=503, detail="The synchronized agent catalog contains no ACTIVE agent.")


@router.post(
    "/ai/jobs/analyze-source",
    response_model=SourceAnalysisJobResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_service_secret)],
    tags=["main backend contract"],
    summary="Analyze a meeting, call, or user message and return approval-gated proposals",
)
async def analyze_source_job(
    payload: SourceAnalysisJobRequest,
    llm_client=Depends(get_llm_client),
    catalog=Depends(get_agent_catalog),
    cache=Depends(get_analysis_cache),
) -> Any:
    """Contract §6. Pure analysis of the inline `context`: returns `{requestId,
    source, actions, analysis}` as raw JSON and never calls back into Main Backend.
    The first successful response per idempotency key is replayed on retries."""
    key = f"{payload.organization_id}:{payload.idempotency_key or payload.job_id}"
    async with cache.lock(key):
        cached = cache.get(key)
        if cached and cached.get("requestId") == payload.job_id and cached.get("source") == payload.source.model_dump():
            return cached

        await _ensure_catalog_ready(catalog, payload.organization_id)
        try:
            result = await analyze_source(payload.model_dump(by_alias=True, exclude_none=True), llm_client, catalog)
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        body = SourceAnalysisJobResponse.model_validate(result).model_dump(by_alias=True, exclude_none=True)
        cache.put(key, body)
        return body


def _resolve_proposal_action_id(request: RefineActionRequest) -> str:
    """Contract §8.2: `proposalId = requestId + ":" + actionId`. Remove the exact
    prefix - never split on a colon, never guess a sequence number."""
    proposal = request.proposal
    action_id: str | None = None
    if proposal.proposal_id:
        for request_id in dict.fromkeys(r for r in (request.request_id, proposal.request_id) if r):
            prefix = f"{request_id}:"
            if proposal.proposal_id.startswith(prefix) and len(proposal.proposal_id) > len(prefix):
                action_id = proposal.proposal_id[len(prefix):]
                break
    action_id = action_id or proposal.action_id
    if not action_id or len(action_id) > 128:
        raise HTTPException(
            status_code=422,
            detail="Could not recover the original actionId: proposal.proposalId must be '{requestId}:{actionId}'.",
        )
    return action_id


@router.post(
    "/ai/actions/refine",
    response_model=RefineActionResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_service_secret)],
    tags=["main backend contract"],
    summary="Apply one clarification answer and return the complete revised action",
)
async def refine_action(
    payload: RefineActionRequest,
    llm_client=Depends(get_llm_client),
) -> Any:
    """Contract §8. Stateless: everything needed is in `proposal`. Preserves
    `actionId`, `actionType` and the `proposedByAgent` snapshot, returns the whole
    whitelisted payload, and returns every still-unanswered question."""
    action_id = _resolve_proposal_action_id(payload)
    try:
        action = await refine_proposal_action(
            llm_client,
            action_id=action_id,
            proposal=payload.proposal.model_dump(by_alias=True, exclude_none=True),
            clarification={"questionId": payload.clarification.question_id, "answer": payload.clarification.answer},
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return RefineActionResponse.model_validate({"action": action}).model_dump(by_alias=True, exclude_none=True)


_STATUS_BY_EVENT = {"AGENT_DISABLED": "DISABLED", "AGENT_ACTIVATED": "ACTIVE"}


@router.post(
    "/ai/agents/events",
    response_model=AgentEventResponse,
    dependencies=[Depends(require_service_secret)],
    tags=["main backend contract"],
    summary="Apply one incremental agent catalog upsert/disable/activate event",
)
async def agent_catalog_event(
    payload: AgentEventRequest,
    catalog=Depends(get_agent_catalog),
) -> AgentEventResponse:
    """Contract §5.2. Idempotent by `eventId` and agent `version`: a duplicate or
    stale event is a successful no-op that still acknowledges the same `eventId`.
    A DISABLED agent is retained for history but never assigned new actions."""
    status = payload.agent.status or _STATUS_BY_EVENT.get(payload.event_type)
    if status is None:
        raise HTTPException(status_code=422, detail="agent.status is required for AGENT_UPSERTED events.")
    entry = AgentCatalogEntry(
        id=payload.agent.id,
        organization_id=payload.organization_id,
        name=payload.agent.name,
        type=payload.agent.type,
        status=status,
        version=payload.agent.version,
        image_url=payload.agent.image_url,
        updated_at=payload.occurred_at,
    )
    catalog.apply_event(payload.event_id, entry)
    return AgentEventResponse(eventId=payload.event_id, accepted=True)


@router.post(
    "/ai/actions/execution-results",
    dependencies=[Depends(require_service_secret)],
    summary="Optional: acknowledge execution-result feedback (not called by Main Backend today)",
)
async def record_execution_result(payload: ExecutionResultRequest) -> dict[str, Any]:
    return {"received": True, "requestId": payload.request_id, "actionId": payload.action_id}


# ---------------------------------------------------------------------------
# Legacy chief-of-staff routes (outside the Main Backend integration contract)
# ---------------------------------------------------------------------------


def _gateway() -> BackendAIGateway:
    return BackendAIGateway()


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


@router.post(
    "/ai/chief-of-staff/reply",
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
    "/ai/chief-of-staff/briefings",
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


@router.post("/ai/agents/{agent_id}/heartbeat", dependencies=[Depends(require_ai_service)], summary="Forward an AI agent heartbeat to the backend")
async def heartbeat(agent_id: str, payload: AgentHeartbeatRequest) -> dict[str, Any]:
    try:
        return await _gateway().heartbeat(payload.organization_id, agent_id, payload.model_dump(by_alias=True, exclude_none=True))
    except AIGatewayError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/ai/jobs/{job_id}/events", dependencies=[Depends(require_ai_service)], summary="Forward a validated AI job event to the backend")
async def job_event(job_id: str, payload: JobEventRequest) -> dict[str, Any]:
    try:
        return await _gateway().report_job_event(payload.organization_id, job_id, payload.model_dump(by_alias=True))
    except AIGatewayError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
