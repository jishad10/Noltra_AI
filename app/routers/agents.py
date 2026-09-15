from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from src.agents import AGENTS, validate_allowed_agents
from src.types import RequestContext

from ..auth import AuthenticatedUser, get_current_user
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
            display_name=a.display_name,
            gender=a.gender,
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
        "go through POST /api/v1/chat so the Chief of Staff can route it.\n\n"
        "Read-only, like POST /api/v1/chat: the agent may look things up but cannot create, "
        "update, or send anything. Tasks and Meetings come only from an approved proposal.\n\n"
        "Requires `Authorization: Bearer <access_token>` - `organization_id` and `user_id` come "
        "from the token's `organizationId`/`sub` claims, not the request body."
    ),
)
async def run_agent(
    agent_name: str,
    payload: AgentRunRequest,
    runner=Depends(get_runner),
    memory=Depends(get_memory),
    user: AuthenticatedUser = Depends(get_current_user),
) -> AgentResultOut:
    if agent_name not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Unknown agent '{agent_name}'. Valid agents: {list(AGENTS)}")

    try:
        allowed_agents = validate_allowed_agents(payload.allowed_agents)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if allowed_agents is not None and agent_name not in allowed_agents:
        raise HTTPException(status_code=403, detail=f"Agent '{agent_name}' is not permitted for this request.")

    ctx = RequestContext(
        organization_id=user.organization_id,
        user_id=user.user_id,
        request_id=str(uuid.uuid4()),
        access_token=user.token,
        allowed_agents=allowed_agents,
        # Read-only for the same reason as /api/v1/chat: closing that route alone
        # would achieve nothing while this one can still run the same tools.
        read_only_only=True,
    )
    business_context = memory.get_relevant_context(user.organization_id, payload.task)
    try:
        result = await runner.run(agent_name, payload.task, ctx, business_context)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return AgentResultOut.model_validate(result)
