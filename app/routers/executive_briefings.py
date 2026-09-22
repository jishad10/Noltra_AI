"""`POST /api/v1/ai/briefings/generate` (AI Chief of Staff contract §4-§11).

Main Backend calls this from a background job with authorized facts; the response
is raw JSON that Main Backend stores and serves. Nothing here reads Main Backend
data, calls a provider, or executes a proposal.

The older `POST /api/v1/ai/chief-of-staff/briefings` route (in `ai_jobs.py`) is a
different, legacy contract - it pulls its own data and posts results back to Main
Backend - and is deliberately left unchanged rather than aliased to this one.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError

from src.briefing_idempotency import DONE, canonical_hash, new_token, wait_for_record
from src.config import settings
from src.executive_briefing import BriefingContractError, BriefingModelError, canonical_input, generate_briefing

from ..auth import require_service_secret_401
from ..deps import get_briefing_store, get_llm_client
from ..schemas import BriefingGenerateRequest, BriefingGenerateResponse

router = APIRouter(prefix="/api/v1", tags=["main backend contract"])


def _conflict(key: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=f"idempotencyKey {key!r} was already used with different canonical input for this organization.",
    )


async def _parse(request: Request) -> BriefingGenerateRequest:
    """Contract §11: an invalid schema, period, type, or fact is 400 (not FastAPI's 422)."""
    try:
        raw = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON.") from exc
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    try:
        return BriefingGenerateRequest.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=jsonable_encoder(exc.errors(include_url=False, include_context=False))) from exc


async def _generate(body: dict[str, Any], llm_client) -> dict[str, Any]:
    try:
        briefing = await generate_briefing(body, llm_client, use_llm=settings.briefing_narrative_llm_enabled)
        return BriefingGenerateResponse.model_validate(briefing).model_dump(by_alias=True, exclude_none=True)
    except BriefingModelError as exc:
        message = str(exc)
        status = 429 if "429" in message or "rate limit" in message.lower() else 503
        raise HTTPException(status_code=status, detail=f"Briefing narrative model unavailable: {message}") from exc
    except (BriefingContractError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=f"Could not produce a briefing that satisfies the output contract: {exc}") from exc


@router.post(
    "/ai/briefings/generate",
    response_model=BriefingGenerateResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(require_service_secret_401)],
    summary="Generate a fact-grounded executive briefing (TODAY, TEAM_CHALLENGES, WEEKLY_REVIEW)",
)
async def generate_executive_briefing(
    request: Request,
    llm_client=Depends(get_llm_client),
    store=Depends(get_briefing_store),
) -> Any:
    payload = await _parse(request)
    body = payload.model_dump(by_alias=True, exclude_none=True)
    idempotency_key = payload.idempotency_key or payload.job_id
    key = f"{payload.organization_id}:{idempotency_key}"
    input_hash = canonical_hash(canonical_input(body))

    record = await store.get(key)
    if record is not None:
        if record.get("hash") != input_hash:
            raise _conflict(idempotency_key)
        if record.get("state") == DONE:
            return record["response"]

    token = new_token()
    if not await store.claim(key, input_hash, token):
        record = await wait_for_record(store, key, timeout=settings.briefing_inflight_wait_seconds)
        if record is not None and record.get("hash") != input_hash:
            raise _conflict(idempotency_key)
        if record is not None and record.get("state") == DONE:
            return record["response"]
        raise HTTPException(status_code=503, detail="A briefing for this idempotency key is still being generated; retry later.")

    try:
        response = await _generate(body, llm_client)
    except BaseException:
        await store.release(key, token)
        raise
    await store.complete(key, input_hash, token, response)
    return response
