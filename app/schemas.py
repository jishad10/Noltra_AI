from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Shared / building-block schemas
# ---------------------------------------------------------------------------


class ToolCallLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tool_name: str
    organization_id: str
    agent_name: str
    request_id: str
    input: dict[str, Any]
    success: bool
    duration_ms: float
    timestamp: str


class PendingConfirmationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tool_name: str
    agent_name: str
    args: dict[str, Any]
    message: str


class AgentResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    agent_name: str
    summary: str
    tool_calls: list[ToolCallLogOut] = Field(default_factory=list)
    data: list[Any] = Field(default_factory=list)
    pending_confirmations: list[PendingConfirmationOut] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# /chat
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    organization_id: str = Field(..., description="Tenant/organization id")
    user_id: str = Field(..., description="Id of the user sending the message")
    message: str = Field(..., description="Typed message or transcribed voice note text")
    confirmed_tool_calls: list[str] = Field(
        default_factory=list,
        description="Tool names the user has explicitly confirmed in this turn (e.g. ['email.send_message'])",
    )


class ChatResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    request_id: str
    summary: str
    agent_results: list[AgentResultOut] = Field(default_factory=list)
    pending_confirmations: list[PendingConfirmationOut] = Field(default_factory=list)
    clarifying_question: str | None = None


# ---------------------------------------------------------------------------
# /agents
# ---------------------------------------------------------------------------


class AgentInfo(BaseModel):
    name: str
    responsibility: str
    tool_categories: list[str]
    read_only_only: bool
    max_tool_calls_per_run: int


class AgentRunRequest(BaseModel):
    organization_id: str
    user_id: str
    task: str = Field(..., description="Self-contained task description for this agent")
    confirmed_tool_calls: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# /tools
# ---------------------------------------------------------------------------


class ToolInfo(BaseModel):
    name: str
    description: str
    category: str
    requires_confirmation: bool
    read_only: bool
    input_schema: dict[str, Any]


# ---------------------------------------------------------------------------
# /memory
# ---------------------------------------------------------------------------


class MemoryContextOut(BaseModel):
    organization_id: str
    context: str


class ConversationTurnOut(BaseModel):
    input: str
    summary: str
    timestamp: str
    agents: list[str]


class EntityFactIn(BaseModel):
    entity_type: Literal["customer", "deal", "contact"]
    entity_id: str
    fact: str


class EntityFactOut(BaseModel):
    type: str
    id: str
    fact: str
    timestamp: str


# ---------------------------------------------------------------------------
# /briefing
# ---------------------------------------------------------------------------


class DailyBriefingOut(BaseModel):
    organization_id: str
    date: str
    summary: str
    highlights: list[dict[str, str]]
    recommendations: list[dict[str, Any]]
    metrics: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------


class HealthOut(BaseModel):
    status: Literal["ok"]
    llm_provider: str
    llm_model: str
    llm_configured: bool
