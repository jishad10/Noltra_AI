from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from src.call_analysis import RecordingAnalyzer
from src.types import RequestContext

from ..auth import AuthenticatedUser, get_current_user
from ..deps import get_llm_client, get_memory, get_registry
from ..schemas import (
    CustomerIntelligenceOut,
    ExtractedTaskOut,
    PatternDetectionOut,
    RecordingAnalysisRequest,
    RecordingAnalysisResponse,
    SentimentAnalysisOut,
    SentimentScoreOut,
)

router = APIRouter(prefix="/api/v1", tags=["recordings"])


@router.post(
    "/recordings/analyze",
    response_model=RecordingAnalysisResponse,
    summary="Analyze a call or meeting recording transcript",
    description=(
        "Send a phone call or Zoom/meeting transcript for the AI Chief of Staff to analyze. "
        "Unlike POST /api/v1/chat, this endpoint never executes anything - it returns a "
        "proposed list of tasks (each tied to one real registered tool, with a body already "
        "validated against that tool's schema and ready to POST), plus sentiment analysis, "
        "customer intelligence, and pattern detection scored out of 100.\n\n"
        "Requires `Authorization: Bearer <access_token>` - `organization_id` and `user_id` come "
        "from the token's `organizationId`/`sub` claims, not the request body."
    ),
)
async def analyze_recording(
    payload: RecordingAnalysisRequest,
    registry=Depends(get_registry),
    memory=Depends(get_memory),
    llm_client=Depends(get_llm_client),
    user: AuthenticatedUser = Depends(get_current_user),
) -> RecordingAnalysisResponse:
    if not payload.transcript.strip():
        raise HTTPException(status_code=422, detail="transcript must not be empty.")

    ctx = RequestContext(
        organization_id=user.organization_id,
        user_id=user.user_id,
        request_id=str(uuid.uuid4()),
        access_token=user.token,
    )
    analyzer = RecordingAnalyzer(registry, llm_client, memory)
    try:
        result = await analyzer.analyze(
            payload.transcript,
            payload.source,
            ctx,
            participants=payload.participants,
            occurred_at=payload.occurred_at,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return RecordingAnalysisResponse(
        request_id=result.request_id,
        agents=result.agents,
        tasks=[
            ExtractedTaskOut(
                name=t.name,
                type=t.type,
                agent_name=t.agent_name,
                tool_name=t.tool_name,
                required_body=t.required_body,
                risk_level=t.risk_level,
            )
            for t in result.tasks
        ],
        sentiment_analysis=SentimentAnalysisOut(
            score=SentimentScoreOut(
                positive=result.sentiment_analysis.positive,
                neutral=result.sentiment_analysis.neutral,
                negative=result.sentiment_analysis.negative,
            )
        ),
        customer_intelligence=CustomerIntelligenceOut(
            health_score=result.customer_intelligence.health_score,
            risk_level=result.customer_intelligence.risk_level,
        ),
        pattern_detection=PatternDetectionOut(
            # This legacy response shape predates optional pattern signals - a signal
            # the model didn't evaluate is reported as 0 here, same as before.
            value_proposition=result.pattern_detection.value_proposition or 0.0,
            pricing_objection=result.pattern_detection.pricing_objection or 0.0,
            budget_approval=result.pattern_detection.budget_approval or 0.0,
            market_trends=result.pattern_detection.market_trends or 0.0,
            follow_up_requests=result.pattern_detection.follow_up_requests or 0.0,
        ),
    )
