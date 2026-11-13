from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from src.action_refinement import refine_action as refine_proposal_action
from src.agent_catalog import AgentCatalogEntry, AgentCatalogError, AgentCatalogStore, fetch_and_reconcile
from src.ai_gateway import AIGatewayError, BackendAIGateway
from src.source_analysis import analyze_source

from ..auth import require_ai_service, require_service_secret
from ..deps import get_agent_catalog, get_analysis_cache, get_llm_client
from ..schemas import (
    AgentEventRequest,
    AgentEventResponse,
    AgentHeartbeatRequest,
    ExecutionResultRequest,
    JobEventRequest,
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
# Backend AI gateway relays
# ---------------------------------------------------------------------------


def _gateway() -> BackendAIGateway:
    return BackendAIGateway()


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
