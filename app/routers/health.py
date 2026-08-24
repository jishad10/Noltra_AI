from __future__ import annotations

from fastapi import APIRouter

from src.config import settings

from ..schemas import HealthOut

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthOut, summary="Service health check")
def health() -> HealthOut:
    return HealthOut(
        status="ok",
        llm_provider="openai",
        llm_model=settings.openai_model,
        llm_configured=settings.llm_configured,
    )
