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
    message: str = Field(..., description="Typed message or transcribed voice note text")
    agent: str | None = Field(
        default=None,
        description=(
            "Optional conversation target: 'orchestrator' (or 'Laura') lets the Chief of Staff route across all six agents; "
            "use a stable id such as 'sales_agent' or a persona name such as 'Stitch' to restrict the turn to one specialist."
        ),
    )
    allowed_agents: list[str] | None = Field(
        default=None,
        description="Optional advanced restriction to a subset of stable ids or persona names. Omit to allow every agent (default).",
    )


class ChatResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    request_id: str
    summary: str
    agent_results: list[AgentResultOut] = Field(default_factory=list)
    pending_confirmations: list[PendingConfirmationOut] = Field(default_factory=list)
    clarifying_question: str | None = None


# ---------------------------------------------------------------------------
# /recordings/analyze
# ---------------------------------------------------------------------------


class RecordingAnalysisRequest(BaseModel):
    transcript: str = Field(..., description="Full call or meeting transcript text")
    source: Literal["call", "zoom", "meeting"] = Field(..., description="Where this recording came from")
    participants: list[str] | None = Field(default=None, description="Names of people on the call/meeting")
    occurred_at: str | None = Field(default=None, description="ISO 8601 timestamp the call/meeting happened at")


class ExtractedTaskOut(BaseModel):
    name: str
    type: str
    agent_name: str
    tool_name: str
    required_body: dict[str, Any] = Field(default_factory=dict)
    risk_level: str | None = None


class SentimentScoreOut(BaseModel):
    positive: float
    neutral: float
    negative: float


class SentimentAnalysisOut(BaseModel):
    score: SentimentScoreOut


class CustomerIntelligenceOut(BaseModel):
    health_score: float
    risk_level: str


class PatternDetectionOut(BaseModel):
    value_proposition: float
    pricing_objection: float
    budget_approval: float
    market_trends: float
    follow_up_requests: float


class RecordingAnalysisResponse(BaseModel):
    request_id: str
    agents: list[str] = Field(default_factory=list)
    tasks: list[ExtractedTaskOut] = Field(default_factory=list)
    sentiment_analysis: SentimentAnalysisOut
    customer_intelligence: CustomerIntelligenceOut
    pattern_detection: PatternDetectionOut


# ---------------------------------------------------------------------------
# /agents
# ---------------------------------------------------------------------------


class AgentInfo(BaseModel):
    name: str
    display_name: str | None = None
    gender: str | None = None
    responsibility: str
    tool_categories: list[str]
    read_only_only: bool
    max_tool_calls_per_run: int


class AgentRunRequest(BaseModel):
    task: str = Field(..., description="Self-contained task description for this agent")
    allowed_agents: list[str] | None = Field(
        default=None,
        description="Restrict this request to a subset of agent names. The path's {agent_name} must be included if set. Omit to allow every agent (default).",
    )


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


# ---------------------------------------------------------------------------
# /ai/jobs and service-to-service gateway
# ---------------------------------------------------------------------------


AISourceType = Literal["CALL_AUDIO", "CALL_TRANSCRIPT", "ZOOM_MEETING", "GOOGLE_MEET", "CHAT_MESSAGE"]


class AIAgentRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)


class AISourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: AISourceType
    id: str = Field(min_length=1, max_length=200)


class SourceAnalysisJobRequest(BaseModel):
    """Work item sent by the backend after it has created an AI job.

    The client intentionally submits source references only: transcript/audio and
    organization data are retrieved from the backend's internal read-only API.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: str = Field(default="1.0", alias="schemaVersion", min_length=1, max_length=20)
    job_id: str = Field(alias="jobId", min_length=1, max_length=200)
    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    agent: AIAgentRef
    source: AISourceRef
    generated_at: str | None = Field(default=None, alias="generatedAt")
    idempotency_key: str | None = Field(default=None, alias="idempotencyKey", min_length=1, max_length=200)


class ProposalSubmissionOut(BaseModel):
    proposal_id: str
    action_type: Literal["CREATE_TASK", "SCHEDULE_MEETING"]
    backend_result: dict[str, Any] = Field(default_factory=dict)


class SourceAnalysisJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_id: str
    organization_id: str
    source: AISourceRef
    analysis: RecordingAnalysisResponse
    submitted_proposals: list[ProposalSubmissionOut] = Field(default_factory=list)


class AgentHeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: str = Field(default="1.0", alias="schemaVersion", min_length=1, max_length=20)
    job_id: str | None = Field(default=None, alias="jobId", max_length=200)
    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    status: Literal["ACTIVE", "IDLE", "DEGRADED", "OFFLINE"]
    reported_at: str = Field(alias="reportedAt", min_length=1, max_length=100)


class JobEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: str = Field(default="1.0", alias="schemaVersion", min_length=1, max_length=20)
    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    agent_id: str = Field(alias="agentId", min_length=1, max_length=200)
    source_type: AISourceType = Field(alias="sourceType")
    source_id: str = Field(alias="sourceId", min_length=1, max_length=200)
    status: Literal["QUEUED", "RUNNING", "COMPLETED", "FAILED"]
    progress: int = Field(ge=0, le=100)
    summary: str | None = Field(default=None, max_length=2000)
    generated_at: str = Field(alias="generatedAt", min_length=1, max_length=100)


# ---------------------------------------------------------------------------
# Chief-of-staff UI jobs (backend -> AI service)
# ---------------------------------------------------------------------------


class MessageReplyJobRequest(BaseModel):
    """A backend-owned message to answer.

    The request deliberately contains references only.  The worker fetches the
    message and its bounded history with its service credential, rather than
    trusting text, a user id, or a browser token supplied by a client.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    message_id: str = Field(alias="messageId", min_length=1, max_length=200)
    response_id: str | None = Field(default=None, alias="responseId", min_length=1, max_length=200)
    run_id: str | None = Field(default=None, alias="runId", min_length=1, max_length=200)
    history_limit: int = Field(default=30, alias="historyLimit", ge=1, le=100)


class MessageReplyJobOut(BaseModel):
    response_id: str
    run_id: str
    content: str
    agent: AIAgentRef
    backend_result: dict[str, Any] = Field(default_factory=dict)


class ExecutiveBriefingJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    briefing_id: str = Field(alias="briefingId", min_length=1, max_length=200)
    type: Literal["DAILY", "TEAM_CHALLENGES", "WEEKLY"]
    period_start: str = Field(alias="periodStart", min_length=1, max_length=100)
    period_end: str = Field(alias="periodEnd", min_length=1, max_length=100)
    run_id: str | None = Field(default=None, alias="runId", min_length=1, max_length=200)


class ExecutiveBriefingJobOut(BaseModel):
    briefing_id: str
    backend_result: dict[str, Any] = Field(default_factory=dict)
