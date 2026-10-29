from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.sse import EventSourceResponse, ServerSentEvent

from src.agents import resolve_agent_reference, validate_allowed_agents
from src.types import RequestContext

from ..auth import AuthenticatedUser, get_current_user
from ..deps import get_orchestrator
from ..schemas import ChatRequest, ChatResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["chat"])

_CHAT_DESCRIPTION = (
    "The single entry point for the AI agent layer. Leave `agent` empty (or set it to "
    "`orchestrator`/`Laura`) and the Chief of Staff routes work across all six agents; set it "
    "to a specialist id or persona name (for example `sales_agent` or `Stitch`) to constrain "
    "the conversation to that agent. The orchestrator then delegates and returns a plain-language summary.\n\n"
    "This route is read-only: agents may look things up but cannot create, update, or send "
    "anything. A Task or Meeting is only ever created by an OWNER/ADMIN approving a stored "
    "action proposal, so no chat message can bypass that approval.\n\n"
    "Requires `Authorization: Bearer <access_token>` - `organization_id` and `user_id` come "
    "from the token's `organizationId`/`sub` claims, not the request body."
)


def chat_turn(payload: ChatRequest, user: AuthenticatedUser = Depends(get_current_user)) -> tuple[str, RequestContext]:
    """Validates the request as a dependency, so it runs before the stream starts and a
    bad request is still a plain JSON 400 rather than an event."""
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
    return payload.message, ctx


@router.post(
    "/chat",
    response_class=EventSourceResponse,
    summary="Send a message to the AI Chief of Staff",
    description=(
        _CHAT_DESCRIPTION + "\n\n"
        "The answer is streamed as Server-Sent Events so the client can show what the AI is "
        "doing while it works:\n\n"
        "- `activity` - a progress step: `{stage, agent, agent_display_name, message, ...}` where "
        "`stage` is `planning`, `delegating`, `tool_started`, `tool_finished`, `agent_finished`, or `reviewing`.\n"
        "- `text_delta` - `{text}`: the next fragment of the summary as it is written.\n"
        "- `text_reset` - `{}`: discard the streamed text so far (it was preamble, not the answer).\n"
        "- `result` - the final `ChatResponse` (`request_id`, `summary`, `agent_results`, "
        "`pending_confirmations`, `clarifying_question`). Always the last event on success.\n"
        "- `error` - `{status, detail}`: the turn failed (`503` model/config unavailable, `500` unexpected). Last event.\n\n"
        "Request errors (400, 401, 422) are returned as normal JSON responses before the stream starts."
    ),
)
async def chat(
    turn: tuple[str, RequestContext] = Depends(chat_turn),
    orchestrator=Depends(get_orchestrator),
) -> AsyncIterable[ServerSentEvent]:
    message, ctx = turn
    events: asyncio.Queue[ServerSentEvent | None] = asyncio.Queue()

    async def on_event(event: str, data: dict[str, Any]) -> None:
        await events.put(ServerSentEvent(event=event, data=data))

    async def run() -> None:
        try:
            result = await orchestrator.handle_user_input(message, ctx, on_event=on_event)
            final = ServerSentEvent(event="result", data=ChatResponse.model_validate(result))
        except RuntimeError as exc:
            final = ServerSentEvent(event="error", data={"status": 503, "detail": str(exc)})
        except Exception:
            logger.exception("Streamed chat turn failed: request_id=%s", ctx.request_id)
            final = ServerSentEvent(event="error", data={"status": 500, "detail": "The chat turn could not be processed."})
        await events.put(final)
        await events.put(None)

    task = asyncio.create_task(run())
    try:
        while (event := await events.get()) is not None:
            yield event
    finally:
        # The client disconnected (or the turn finished): don't keep spending model
        # calls on an answer nobody will read.
        task.cancel()
