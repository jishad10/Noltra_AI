from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from src.briefing import generate_daily_briefing

from ..deps import get_llm_client, get_memory, get_registry
from ..schemas import DailyBriefingOut

router = APIRouter(prefix="/api/v1/briefing", tags=["briefing"])


@router.get(
    "/{organization_id}",
    response_model=DailyBriefingOut,
    summary="Generate the daily executive briefing",
    description=(
        "Runs the Business Strategy Agent in read-only briefing mode over the last `hours` of "
        "activity and returns a structured summary/highlights/recommendations/metrics object "
        "suitable for direct UI rendering. In production this same call is what a scheduled job "
        "would invoke each morning per organization."
    ),
)
async def get_briefing(
    organization_id: str,
    hours: int = Query(24, ge=1, le=24 * 30, description="Lookback window in hours"),
    registry=Depends(get_registry),
    memory=Depends(get_memory),
    llm_client=Depends(get_llm_client),
) -> DailyBriefingOut:
    briefing = await generate_daily_briefing(organization_id, registry, memory, llm_client, hours=hours)
    return DailyBriefingOut.model_validate(briefing.__dict__)
