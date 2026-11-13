from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from src.briefing_contract import BriefingContractError
from src.briefing_idempotency import IdempotencyStoreUnavailable
from src.config import settings
from src.executive_briefing import (
    BriefingModelError,
    BriefingModelRateLimited,
    BriefingModelTimeout,
    briefing_fingerprint,
    generate_executive_briefing,
)

from ..auth import require_briefing_service_secret
from ..deps import get_briefing_store, get_llm_client
from ..schemas import ExecutiveBriefingRequest, ExecutiveBriefingResponse

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.25


class _BadRequestRoute(APIRoute):
    """Handoff §7: an invalid request is a terminal 400 (FastAPI's default is 422,
    which the contract reserves for valid-but-unprocessable input). Only the
    location and kind of each error are returned - never the submitted values,
    which may be tenant facts."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def route_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                errors = [f"{'.'.join(str(p) for p in err.get('loc', ()) if p != 'body') or 'body'}: {err.get('msg', 'invalid')}" for err in exc.errors()[:5]]
                return JSONResponse(status_code=400, content={"detail": f"Invalid executive briefing request: {'; '.join(errors)}"[:1000]})

        return route_handler


router = APIRouter(prefix="/api/v1", tags=["main backend contract"], route_class=_BadRequestRoute)


@router.post(
    "/ai/briefings/generate",
    response_model=ExecutiveBriefingResponse,
    dependencies=[Depends(require_briefing_service_secret)],
    summary="Generate a UI-ready Chief of Staff executive briefing from a supplied fact envelope",
    responses={
        400: {"description": "Invalid request"},
        401: {"description": "Missing or invalid shared secret"},
        408: {"description": "Processing timeout (retryable)"},
        409: {"description": "idempotencyKey reused with different input"},
        429: {"description": "Model rate limited (retryable)"},
        503: {"description": "Model unavailable (retryable)"},
    },
)
async def generate_briefing(
    payload: ExecutiveBriefingRequest,
    llm_client=Depends(get_llm_client),
    store=Depends(get_briefing_store),
) -> Any:
    """Handoff §1-§7. Transforms only the supplied facts and returns the briefing
    object directly (no wrapper). Never calls back into the Main Backend.

    Idempotent per `organizationId` + `idempotencyKey`: an identical replay - or a
    concurrent duplicate - returns the first stored response; a changed input is
    a 409."""
    request = payload.model_dump(by_alias=True, mode="json")
    key = f"{payload.organization_id}:{payload.idempotency_key}"
    fingerprint = briefing_fingerprint(request)
    owner = uuid.uuid4().hex
    log_ctx = {"jobId": payload.job_id, "organizationId": payload.organization_id, "briefingType": payload.briefing_type}

    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.briefing_wait_seconds
    while True:
        try:
            claim = await asyncio.to_thread(store.claim, key, fingerprint, owner)
        except IdempotencyStoreUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if claim.state == "CONFLICT":
            raise HTTPException(status_code=409, detail="idempotencyKey was already used with a different briefing input.")
        if claim.state == "DONE":
            logger.info("Executive briefing replayed: %s", log_ctx)
            return JSONResponse(claim.response)
        if claim.state == "CLAIMED":
            break
        if loop.time() >= deadline:
            raise HTTPException(status_code=408, detail="A duplicate request for this briefing is still being processed.")
        await asyncio.sleep(_POLL_SECONDS)

    # Without an API key there is no model to call: return the deterministic,
    # fully grounded briefing rather than failing every request.
    model = llm_client if llm_client is not None and getattr(llm_client, "configured", True) else None
    completed = False
    try:
        try:
            response = await generate_executive_briefing(request, model, timeout=settings.briefing_llm_timeout_seconds)
        except BriefingModelTimeout as exc:
            raise HTTPException(status_code=408, detail=str(exc)) from exc
        except BriefingModelRateLimited as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except BriefingModelError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except BriefingContractError as exc:
            logger.error("Executive briefing failed contract validation: %s problems=%s", log_ctx, exc.problems[:10])
            raise HTTPException(status_code=500, detail="The generated briefing failed contract validation.") from exc
        except Exception as exc:
            logger.exception("Executive briefing generation failed: %s", log_ctx)
            raise HTTPException(status_code=500, detail="Executive briefing generation failed.") from exc
        try:
            stored = await asyncio.to_thread(store.complete, key, owner, response)
        except IdempotencyStoreUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        completed = True
    finally:
        if not completed:
            await asyncio.shield(asyncio.to_thread(store.release, key, owner))
    logger.info("Executive briefing generated: %s model=%s", log_ctx, model is not None)
    return JSONResponse(stored)
