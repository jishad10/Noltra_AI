from __future__ import annotations

import asyncio
import hmac
import logging
import uuid
from typing import Any, Callable

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError

from src.chat_turn import ChatTurnError, chat_fingerprint, run_chat_turn
from src.config import settings

from ..auth import ai_service_secret_scheme
from ..deps import get_backend_context_client, get_chat_history_loader, get_chat_store, get_llm_client
from ..schemas import AiChatTurnRequest, AiChatTurnResponse, ChatErrorOut

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.25


def _error(exc: ChatTurnError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.body())


class _ChatRoute(APIRoute):
    """Contract §11: every failure is a bounded `{code, message, retryable}` body.
    An invalid request is a terminal 400 (FastAPI's default is 422, which the
    contract reserves for valid-but-unprocessable turns). Only the location and
    kind of each error are returned - never submitted values, which may be
    private message text."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def route_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                errors = [f"{'.'.join(str(p) for p in err.get('loc', ()) if p != 'body') or 'body'}: {err.get('msg', 'invalid')}" for err in exc.errors()[:5]]
                message = f"The chat turn request is invalid: {'; '.join(errors)}"[:1000]
                return _error(ChatTurnError(400, "INVALID_CHAT_REQUEST", message, False))
            except ChatTurnError as exc:
                return _error(exc)

        return route_handler


def require_chat_service_secret(secret: str | None = Depends(ai_service_secret_scheme)) -> None:
    configured = settings.ai_actions_shared_secret
    if not configured or not secret or not hmac.compare_digest(secret.encode(), configured.encode()):
        raise ChatTurnError(401, "UNAUTHORIZED", "Missing or invalid x-ai-actions-secret header.", False)


router = APIRouter(prefix="/api/v1", tags=["main backend contract"], route_class=_ChatRoute)

_ERRORS = {
    400: "Invalid request contract",
    401: "Missing or invalid shared secret",
    408: "Processing timeout (retryable)",
    409: "idempotencyKey reused with a different chat turn",
    422: "No valid result could be produced safely",
    429: "Model rate limited (retryable)",
    500: "Internal error (retryable)",
    503: "Model unavailable (retryable)",
}


@router.post(
    "/ai/chat",
    response_model=AiChatTurnResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_chat_service_secret)],
    summary="Answer one organizer chat turn with a reply and exactly one structured result",
    responses={status: {"model": ChatErrorOut, "description": description} for status, description in _ERRORS.items()},
)
async def chat_turn(
    payload: AiChatTurnRequest,
    llm_client=Depends(get_llm_client),
    store=Depends(get_chat_store),
    history_loader=Depends(get_chat_history_loader),
    context_client=Depends(get_backend_context_client),
) -> Any:
    """AI Chat contract: returns a reply plus one `MESSAGE`, `CLARIFICATION`,
    `TASK_PROPOSAL`, or `MEETING_PROPOSAL` result as raw JSON. Never creates a
    task or meeting, never calls analyze-source, and never writes to Main Backend.
    When `requester.userId` is sent, it reads customers and calendar availability
    from Main Backend's internal context routes to ground the reply.

    Idempotent per `organizationId` + `idempotencyKey`: an identical replay - or a
    concurrent duplicate - returns the first stored response; a changed input is
    a 409."""
    request = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    key = f"{payload.organization_id}:{payload.idempotency_key}"
    fingerprint = chat_fingerprint(request)
    owner = uuid.uuid4().hex
    # Identifiers only: message text and history are private and never logged.
    log_ctx = {"turnId": payload.turn_id, "organizationId": payload.organization_id, "conversationId": payload.conversation.id}

    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.chat_wait_seconds
    while True:
        claim = await asyncio.to_thread(store.claim, key, fingerprint, owner)
        if claim.state == "CONFLICT":
            raise ChatTurnError(409, "IDEMPOTENCY_CONFLICT", "idempotencyKey was already used with a different chat turn.", False)
        if claim.state == "DONE":
            logger.info("Chat turn replayed: %s", log_ctx)
            return JSONResponse(claim.response)
        if claim.state == "CLAIMED":
            break
        if loop.time() >= deadline:
            raise ChatTurnError(408, "CHAT_TIMEOUT", "A duplicate request for this chat turn is still being processed.", True)
        await asyncio.sleep(_POLL_SECONDS)

    completed = False
    try:
        if llm_client is None or not getattr(llm_client, "configured", True):
            raise ChatTurnError(503, "MODEL_UNAVAILABLE", "The chat model is not configured.", True)
        try:
            response = await run_chat_turn(request, llm_client, timeout=settings.chat_llm_timeout_seconds, history_loader=history_loader, context_client=context_client)
            AiChatTurnResponse.model_validate(response)
        except ChatTurnError:
            raise
        except ValidationError as exc:
            logger.error("Chat turn failed response validation: %s problems=%s", log_ctx, [e.get("loc") for e in exc.errors()[:10]])
            raise ChatTurnError(422, "CHAT_RESULT_INVALID", "The chat turn result failed contract validation.", False) from exc
        except Exception as exc:
            logger.exception("Chat turn failed: %s", log_ctx)
            raise ChatTurnError(500, "INTERNAL_ERROR", "The chat turn could not be processed.", True) from exc
        stored = await asyncio.to_thread(store.complete, key, owner, response)
        completed = True
    finally:
        if not completed:
            await asyncio.shield(asyncio.to_thread(store.release, key, owner))
    logger.info("Chat turn answered: %s result=%s", log_ctx, stored["result"]["type"])
    return JSONResponse(stored)
