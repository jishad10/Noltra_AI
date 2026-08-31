from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from src.agents import validate_allowed_agents
from src.types import RequestContext

from ..auth import AuthenticatedUser, get_current_user
from ..deps import get_orchestrator
from ..schemas import ChatRequest, ChatResponse

router = APIRouter(prefix="/api/v1", tags=["chat"])


@router.post(
    "/chat",
    response_model=ChatResponse,
    summary="Send a message to the AI Chief of Staff",
    description=(
        "The single entry point for the AI agent layer. The orchestrator classifies intent, "
        "delegates to one or more specialized agents, and returns a plain-language summary. "
        "If a tool requires confirmation (e.g. sending an email), the response's "
        "`pending_confirmations` list is populated instead of the action being taken - resend "
        "the same request with those tool names included in `confirmed_tool_calls` to proceed.\n\n"
        "Requires `Authorization: Bearer <access_token>` - `organization_id` and `user_id` come "
        "from the token's `organizationId`/`sub` claims, not the request body."
    ),
)
async def chat(
    payload: ChatRequest,
    orchestrator=Depends(get_orchestrator),
    user: AuthenticatedUser = Depends(get_current_user),
) -> ChatResponse:
    try:
        allowed_agents = validate_allowed_agents(payload.allowed_agents)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ctx = RequestContext(
        organization_id=user.organization_id,
        user_id=user.user_id,
        request_id=str(uuid.uuid4()),
        confirmed_tool_calls=frozenset(payload.confirmed_tool_calls),
        access_token=user.token,
        allowed_agents=allowed_agents,
    )
    try:
        result = await orchestrator.handle_user_input(payload.message, ctx)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return ChatResponse.model_validate(result)
