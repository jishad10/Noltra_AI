from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from src.types import RequestContext

from ..auth import get_access_token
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
        "the same request with those tool names included in `confirmed_tool_calls` to proceed."
    ),
)
async def chat(
    payload: ChatRequest,
    orchestrator=Depends(get_orchestrator),
    access_token: str | None = Depends(get_access_token),
) -> ChatResponse:
    ctx = RequestContext(
        organization_id=payload.organization_id,
        user_id=payload.user_id,
        request_id=str(uuid.uuid4()),
        confirmed_tool_calls=frozenset(payload.confirmed_tool_calls),
        access_token=access_token,
    )
    try:
        result = await orchestrator.handle_user_input(payload.message, ctx)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return ChatResponse.model_validate(result)
