from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from src.agents import AGENTS
from src.types import RequestContext

from ..auth import get_access_token
from ..deps import get_memory, get_runner
from ..schemas import AgentInfo, AgentResultOut, AgentRunRequest

router = APIRouter(prefix="/api/v1", tags=["agents"])


@router.get(
    "/agents",
    response_model=list[AgentInfo],
    summary="List specialized agents",
    description="Returns every specialized agent's routing description and tool scope.",
)
def list_agents() -> list[AgentInfo]:
    return [
        AgentInfo(
            name=a.name,
            responsibility=a.responsibility,
            tool_categories=list(a.tool_categories),
            read_only_only=a.read_only_only,
            max_tool_calls_per_run=a.max_tool_calls_per_run,
        )
        for a in AGENTS.values()
    ]


@router.post(
    "/agents/{agent_name}/run",
    response_model=AgentResultOut,
    summary="Run a single specialized agent directly",
    description=(
        "Bypasses the orchestrator and runs one agent with a task description you provide "
        "directly. Useful for debugging/testing an agent in isolation - normal traffic should "
        "go through POST /api/v1/chat so the Chief of Staff can route it."
    ),
)
async def run_agent(
    agent_name: str,
    payload: AgentRunRequest,
    runner=Depends(get_runner),
    memory=Depends(get_memory),
    access_token: str | None = Depends(get_access_token),
) -> AgentResultOut:
    if agent_name not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Unknown agent '{agent_name}'. Valid agents: {list(AGENTS)}")

    ctx = RequestContext(
        organization_id=payload.organization_id,
        user_id=payload.user_id,
        request_id=str(uuid.uuid4()),
        confirmed_tool_calls=frozenset(payload.confirmed_tool_calls),
        access_token=access_token,
    )
    business_context = memory.get_relevant_context(payload.organization_id, payload.task)
    try:
        result = await runner.run(agent_name, payload.task, ctx, business_context)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return AgentResultOut.model_validate(result)
