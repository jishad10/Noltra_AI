from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from src.agents import resolve_agent_reference, validate_allowed_agents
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
        "The single entry point for the AI agent layer. Leave `agent` empty (or set it to "
        "`orchestrator`/`Laura`) and the Chief of Staff routes work across all six agents; set it "
        "to a specialist id or persona name (for example `sales_agent` or `Stitch`) to constrain "
        "the conversation to that agent. The orchestrator then delegates and returns a plain-language summary.\n\n"
        "This route is read-only: agents may look things up but cannot create, update, or send "
        "anything. A Task or Meeting is only ever created by an OWNER/ADMIN approving a stored "
        "action proposal, so no chat message can bypass that approval.\n\n"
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
        selected_agent = resolve_agent_reference(payload.agent) if payload.agent else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if selected_agent is not None:
        if allowed_agents is not None and selected_agent not in allowed_agents:
            raise HTTPException(status_code=400, detail="agent must be included in allowed_agents when both fields are provided.")
        allowed_agents = frozenset({selected_agent})

    ctx = RequestContext(
        organization_id=user.organization_id,
        user_id=user.user_id,
        request_id=str(uuid.uuid4()),
        access_token=user.token,
        allowed_agents=allowed_agents,
        # A Task or Meeting may only ever come from an OWNER/ADMIN approving a
        # stored proposal. Without this, a chat message reaches a mutating tool
        # directly on the caller's own token and bypasses that approval entirely.
        read_only_only=True,
    )
    try:
        result = await orchestrator.handle_user_input(payload.message, ctx)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return ChatResponse.model_validate(result)
