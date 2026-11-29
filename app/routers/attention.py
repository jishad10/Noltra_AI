from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from src.attention import assess_attention

from ..auth import require_service_secret
from ..deps import get_llm_client

router = APIRouter(prefix="/api/v1", tags=["main backend contract"])

Urgency = Literal["URGENT", "IMPORTANT", "CAN_WAIT"]


class AttentionSignalIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Lenient on purpose: one odd signal must not reject the whole report.
    # Long text is truncated and an unknown urgency falls back in src/attention.py.
    id: str = Field(min_length=1, max_length=200)
    kind: str = Field(min_length=1, max_length=50)
    urgency: str = Field(max_length=30)
    title: str = Field(max_length=10_000)
    detail: str = Field(default="", max_length=20_000)
    recommended_action: str = Field(default="", alias="recommendedAction", max_length=10_000)
    age_days: float | None = Field(default=None, alias="ageDays")
    due_at: str | None = Field(default=None, alias="dueAt", max_length=100)
    facts: dict[str, Any] = Field(default_factory=dict)


class AttentionAssessRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_version: str = Field(default="1.0", alias="schemaVersion", max_length=20)
    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    organization: dict[str, Any] = Field(default_factory=dict)
    requester: dict[str, Any] = Field(default_factory=dict)
    timezone: str | None = Field(default=None, max_length=100)
    now: str | None = Field(default=None, max_length=100)
    signals: list[AttentionSignalIn] = Field(default_factory=list, max_length=100)


class AttentionItemOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    signal_id: str = Field(alias="signalId")
    urgency: Urgency
    headline: str
    why: str
    recommended_action: str = Field(alias="recommendedAction")


class AttentionAssessResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    summary: str
    items: list[AttentionItemOut]


@router.post(
    "/ai/attention/assess",
    response_model=AttentionAssessResponse,
    response_model_by_alias=True,
    dependencies=[Depends(require_service_secret)],
    summary="Rank and word the proactive monitor's signals (urgent / important / can wait)",
)
async def assess(payload: AttentionAssessRequest, llm_client=Depends(get_llm_client)) -> Any:
    """Main Backend sends the signals it found; this returns Laura's ranked,
    worded report. It never adds an item that was not supplied."""
    return await assess_attention(payload.model_dump(by_alias=True, mode="json"), llm_client)
