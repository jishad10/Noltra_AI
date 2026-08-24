from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from src.agents import AGENTS

from ..deps import get_registry
from ..schemas import ToolInfo

router = APIRouter(prefix="/api/v1", tags=["tools"])


def _to_info(tool) -> ToolInfo:
    return ToolInfo(
        name=tool.name,
        description=tool.description,
        category=tool.category,
        requires_confirmation=tool.requires_confirmation,
        read_only=tool.read_only,
        input_schema=tool.json_schema(),
    )


@router.get(
    "/tools",
    response_model=list[ToolInfo],
    summary="List every registered tool",
    description="The full tool registry - every API/integration any agent can call, with its JSON Schema.",
)
def list_tools(registry=Depends(get_registry)) -> list[ToolInfo]:
    return [_to_info(t) for t in registry.all_tools()]


@router.get(
    "/tools/agent/{agent_name}",
    response_model=list[ToolInfo],
    summary="List tools scoped to one agent",
    description="The least-privilege tool subset a given specialized agent actually has access to.",
)
def list_tools_for_agent(agent_name: str, registry=Depends(get_registry)) -> list[ToolInfo]:
    if agent_name not in AGENTS:
        raise HTTPException(status_code=404, detail=f"Unknown agent '{agent_name}'. Valid agents: {list(AGENTS)}")
    agent = AGENTS[agent_name]
    tools = registry.get_tools_for_categories(agent.tool_categories, agent.read_only_only)
    return [_to_info(t) for t in tools]
