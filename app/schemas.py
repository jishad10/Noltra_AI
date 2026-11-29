from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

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


AISourceType = Literal["CALL_AUDIO", "CALL_TRANSCRIPT", "ZOOM_MEETING", "GOOGLE_MEET", "USER_MESSAGE"]


class AIAgentRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)


class AISourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: AISourceType
    id: str = Field(min_length=1, max_length=200)


AgentCategory = Literal["SALES", "OPERATIONS", "SUPPORT", "MARKETING", "STRATEGY", "CHIEF_OF_STAFF", "DESIGN", "CUSTOM"]
# UPDATE_CONTACT: lead status / AI note on a Noltra customer; CREATE_SUPPORT_TICKET: a customer issue.
ActionType = Literal["CREATE_TASK", "SCHEDULE_MEETING", "UPDATE_CONTACT", "CREATE_SUPPORT_TICKET"]


class ActionAgentRef(BaseModel):
    """The agent identity carried on every proposed action, matching the Main Backend
    proposal schema (`id`, `name`, `type`)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    type: AgentCategory


class TranscriptContextIn(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    # May be empty (a silent call): that is a genuine no-action result, not a 422.
    text: str = ""
    segments: list[Any] = Field(default_factory=list)
    word_count: int | None = Field(default=None, alias="wordCount")
    language_code: str | None = Field(default=None, alias="languageCode")


class MeetingContextIn(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    platform: str | None = None
    # Normally display names; `{name, email}` objects are also accepted so a known
    # participant email can fill `invitees` without a clarification question.
    participants: list[Any] = Field(default_factory=list)
    transcript_available: bool | None = Field(default=None, alias="transcriptAvailable")


class OrganizationContextIn(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    organization_id: str | None = Field(default=None, alias="organizationId")
    name: str | None = None
    timezone: str | None = None
    language: str | None = None
    industry: str | None = None
    business_size: str | None = Field(default=None, alias="businessSize")
    business_hours: dict[str, Any] = Field(default_factory=dict, alias="businessHours")


class RequesterContextIn(BaseModel):
    """Present when the source has an identifiable Main Backend user (meeting
    organizer, CEO message sender). Its `timezone`, when valid, is Main Backend's
    first choice when resolving `effectiveTimezone`."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    user_id: str | None = Field(default=None, alias="userId")
    name: str | None = None
    timezone: str | None = None
    language: str | None = None


class AnalysisContextIn(BaseModel):
    """Bounded context Main Backend prepares inline. The AI service must analyze this
    directly instead of calling back for source or organization data."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    organization_id: str | None = Field(default=None, alias="organizationId")
    source: AISourceRef | None = None
    occurred_at: str | None = Field(default=None, alias="occurredAt")
    organization: OrganizationContextIn | None = None
    requester: RequesterContextIn | None = None
    # Main Backend's already-resolved default interpretation timezone (requester's
    # IANA timezone, else organization's). Must be used as-is; never replaced with
    # a hard-coded Asia/Dhaka, UTC, or this service's own server timezone.
    effective_timezone: str | None = Field(default=None, alias="effectiveTimezone")
    meeting: MeetingContextIn | None = None
    call: dict[str, Any] | None = None
    # Meeting and call sources carry a transcript; USER_MESSAGE sources carry the
    # message, its conversation, attachments and pending proposals instead.
    transcript: TranscriptContextIn | None = None
    conversation_id: str | None = Field(default=None, alias="conversationId")
    latest_message_id: str | None = Field(default=None, alias="latestMessageId")
    message: dict[str, Any] | None = None
    conversation: dict[str, Any] | None = None
    attachments: list[Any] = Field(default_factory=list)
    pending_proposals: list[Any] = Field(default_factory=list, alias="pendingProposals")


class SourceAnalysisJobRequest(BaseModel):
    """The analyze-source request body. Transcript/organization data arrives inline in
    `context`; the AI service must not call back to the backend to fetch it.

    There is deliberately no `agent` field: the Main Backend does not choose or
    assign an AI agent. This service's master agent/orchestrator selects
    `proposedByAgent` per action from its own synchronized catalog (see
    `src/agent_catalog.py`).
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    schema_version: str = Field(default="1.0", alias="schemaVersion", min_length=1, max_length=20)
    job_id: str = Field(alias="jobId", min_length=1, max_length=200)
    idempotency_key: str | None = Field(default=None, alias="idempotencyKey", max_length=200)
    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    source: AISourceRef
    context: AnalysisContextIn
    generated_at: str | None = Field(default=None, alias="generatedAt")


class EvidenceItemOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    text: str = Field(min_length=1, max_length=5_000)
    speaker: str | None = None
    start_time_seconds: float | None = Field(default=None, alias="startTimeSeconds")
    end_time_seconds: float | None = Field(default=None, alias="endTimeSeconds")


class ClarificationQuestionOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1, max_length=128)
    field: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=2_000)
    # Free-form per contract §6.7 (e.g. "datetime", "email", "choice"), max 32 chars.
    input_type: str | None = Field(default=None, alias="inputType", max_length=32)
    required: bool = True

    @field_validator("input_type", mode="before")
    @classmethod
    def _normalize_input_type(cls, value: Any) -> Any:
        # A stored proposal echoed back on /actions/refine can still carry the
        # uppercase casing this service emitted earlier.
        return value.strip().lower() or None if isinstance(value, str) else value


class ProposedActionOut(BaseModel):
    """Action-level `riskLevel` is deliberately not part of this schema - it isn't
    persisted in the MVP action schema. Use `payload.priority` (CREATE_TASK) and
    `analysis.customerIntelligence.riskLevel` instead."""

    model_config = ConfigDict(populate_by_name=True)

    action_id: str = Field(alias="actionId", min_length=1, max_length=128)
    action_type: ActionType = Field(alias="actionType")
    proposed_by_agent: ActionAgentRef = Field(alias="proposedByAgent")
    payload: dict[str, Any]
    confidence: float = Field(ge=0, le=1)
    evidence: list[EvidenceItemOut] = Field(default_factory=list)
    clarification_questions: list[ClarificationQuestionOut] | None = Field(default=None, alias="clarificationQuestions", max_length=10)


class SentimentScoreOutV2(BaseModel):
    positive: float
    neutral: float
    negative: float


class SentimentAnalysisSnapshot(BaseModel):
    score: SentimentScoreOutV2


class CustomerIntelligenceSnapshot(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    health_score: float = Field(alias="healthScore")
    risk_level: str = Field(alias="riskLevel")


class PatternDetectionSnapshot(BaseModel):
    """Each signal is individually optional: a missing signal means "not
    evaluated/not enough evidence"; `0` means it was evaluated and not detected.
    Serialize with `exclude_none` so an unassessed signal is omitted, never a `0`."""

    model_config = ConfigDict(populate_by_name=True)

    value_proposition: float | None = Field(default=None, alias="valueProposition", ge=0, le=100)
    pricing_objection: float | None = Field(default=None, alias="pricingObjection", ge=0, le=100)
    budget_approval: float | None = Field(default=None, alias="budgetApproval", ge=0, le=100)
    market_trends: float | None = Field(default=None, alias="marketTrends", ge=0, le=100)
    follow_up_requests: float | None = Field(default=None, alias="followUpRequests", ge=0, le=100)


ClassifiedSegmentCategory = Literal["OBJECTION", "COMMITMENT", "ACTION_ITEM"]


class ClassifiedSegmentOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    # Main Backend persists classified transcript segments as entities, so every
    # returned segment needs a stable, non-empty identifier.  Do not make this
    # optional: an otherwise useful analysis must never make the entire AI
    # response fail validation and be retried by the queue.
    id: str = Field(min_length=1, max_length=128)
    category: ClassifiedSegmentCategory
    text: str = Field(min_length=1, max_length=5_000)
    speaker: str | None = None
    start_time_seconds: float | None = Field(default=None, alias="startTimeSeconds")
    end_time_seconds: float | None = Field(default=None, alias="endTimeSeconds")
    confidence: float | None = Field(default=None, ge=0, le=1)


class AnalysisSummaryOut(BaseModel):
    """A short prose overview, then organized bullet points (important information,
    decisions, customer requests, next steps)."""

    text_summary: str = Field(min_length=1, max_length=2_000)
    bullet_point: list[str] = Field(default_factory=list, max_length=15)


class AnalysisSnapshotOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    summary: AnalysisSummaryOut | None = None
    overall_confidence: float | None = Field(default=None, alias="overallConfidence", ge=0, le=1)
    sentiment_analysis: SentimentAnalysisSnapshot = Field(alias="sentimentAnalysis")
    customer_intelligence: CustomerIntelligenceSnapshot = Field(alias="customerIntelligence")
    pattern_detection: PatternDetectionSnapshot = Field(alias="patternDetection")
    classified_segments: list[ClassifiedSegmentOut] = Field(default_factory=list, alias="classifiedSegments", max_length=500)


class SourceAnalysisJobResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    request_id: str = Field(alias="requestId", max_length=200)
    source: AISourceRef
    actions: list[ProposedActionOut]
    analysis: AnalysisSnapshotOut


# ---------------------------------------------------------------------------
# /ai/actions/refine
# ---------------------------------------------------------------------------


class RefineProposalIn(BaseModel):
    """The complete Main Backend proposal being refined. It carries no `actionId`:
    the AI service recovers it by removing the exact `{requestId}:` prefix from
    `proposalId` (an explicit `actionId`, if ever sent, is only a fallback)."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str | None = None
    schema_version: str | None = Field(default=None, alias="schemaVersion")
    action_id: str | None = Field(default=None, alias="actionId", max_length=128)
    proposal_id: str | None = Field(default=None, alias="proposalId", max_length=400)
    request_id: str | None = Field(default=None, alias="requestId", max_length=200)
    action_type: ActionType = Field(alias="actionType")
    proposed_by_agent: ActionAgentRef = Field(alias="proposedByAgent")
    source: AISourceRef | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    confidence: float | None = None
    evidence: list[Any] = Field(default_factory=list)
    clarification_questions: list[ClarificationQuestionOut] = Field(default_factory=list, alias="clarificationQuestions")
    clarification_answers: dict[str, str] = Field(default_factory=dict, alias="clarificationAnswers")
    revision: int | None = None
    status: str | None = None


class ClarificationAnswerIn(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    question_id: str = Field(alias="questionId", min_length=1, max_length=128)
    answer: str = Field(min_length=1, max_length=2000)


class RefineActionRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    request_id: str = Field(alias="requestId", min_length=1, max_length=200)
    proposal: RefineProposalIn
    clarification: ClarificationAnswerIn


class RefineActionResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    action: ProposedActionOut


# ---------------------------------------------------------------------------
# /ai/agents/events - agent catalog synchronization (MVP API contract §0.2)
# ---------------------------------------------------------------------------

AgentSyncStatus = Literal["ACTIVE", "DISABLED"]
AgentEventType = Literal["AGENT_UPSERTED", "AGENT_DISABLED", "AGENT_ACTIVATED"]


class AgentEventPayloadIn(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    image_url: str | None = Field(default=None, alias="imageUrl")
    type: AgentCategory
    # Derived from eventType when omitted (AGENT_DISABLED -> DISABLED, AGENT_ACTIVATED -> ACTIVE).
    status: AgentSyncStatus | None = None
    version: int = Field(ge=0)


class AgentEventRequest(BaseModel):
    """One incremental Main Backend agent-catalog change (contract §5.2). Agents are
    a global catalog, so no organization id is required."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    schema_version: str = Field(default="1.0", alias="schemaVersion", min_length=1, max_length=20)
    event_id: str = Field(alias="eventId", min_length=1, max_length=200)
    event_type: AgentEventType = Field(alias="eventType")
    organization_id: str | None = Field(default=None, alias="organizationId", max_length=200)
    agent: AgentEventPayloadIn
    occurred_at: str | None = Field(default=None, alias="occurredAt")


class AgentEventResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    event_id: str = Field(alias="eventId")
    accepted: bool


# ---------------------------------------------------------------------------
# /ai/actions/execution-results (optional, not yet called by Main Backend)
# ---------------------------------------------------------------------------


class ExecutionTargetIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: Literal["TASK", "MEETING"]
    id: str


class ExecutionResultRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    request_id: str = Field(alias="requestId", min_length=1, max_length=200)
    proposal_id: str | None = Field(default=None, alias="proposalId", max_length=200)
    action_id: str = Field(alias="actionId", min_length=1, max_length=200)
    status: Literal["EXECUTED", "FAILED"]
    target: ExecutionTargetIn | None = None
    executed_at: str | None = Field(default=None, alias="executedAt")
    error: str | None = None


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


# ---------------------------------------------------------------------------
# /ai/briefings/generate - Executive Briefing handoff (Main Backend -> AI Backend)
# ---------------------------------------------------------------------------

BriefingType = Literal["TODAY", "TEAM_CHALLENGES", "WEEKLY_REVIEW"]
FactAvailability = Literal["AVAILABLE", "PARTIAL", "UNAVAILABLE"]
BriefingUnit = Literal["COUNT", "PERCENT", "CURRENCY_USD", "MINUTES", "HOURS", "SCORE", "TEXT"]
BriefingSeverity = Literal["INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"]


class _BriefingModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


def _parse_instant(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("must be an ISO-8601 instant") from exc
    if parsed.tzinfo is None:
        raise ValueError("must be an ISO-8601 instant with a UTC offset")
    return parsed


class BriefingPeriodIn(_BriefingModel):
    """Kept as the exact strings sent: the response must echo them unchanged."""

    start: str = Field(min_length=1, max_length=64)
    end: str = Field(min_length=1, max_length=64)
    timezone: str = Field(min_length=1, max_length=64)

    @field_validator("start", "end")
    @classmethod
    def _instant(cls, value: str) -> str:
        _parse_instant(value)
        return value

    @field_validator("timezone")
    @classmethod
    def _iana(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("must be an IANA timezone") from exc
        return value

    @model_validator(mode="after")
    def _ordered(self) -> "BriefingPeriodIn":
        if _parse_instant(self.start) >= _parse_instant(self.end):
            raise ValueError("period.start must be before period.end")
        return self


class BriefingRequesterIn(_BriefingModel):
    user_id: str = Field(min_length=1, max_length=200)
    name: str = Field(max_length=300)
    language: str = Field(min_length=1, max_length=35)
    scope_hash: str = Field(min_length=1, max_length=512)


class BriefingOrganizationIn(_BriefingModel):
    name: str = Field(max_length=300)
    industry: str | None = Field(default=None, max_length=300)


class BriefingAgentIn(_BriefingModel):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(max_length=200)
    type: str = Field(max_length=100)
    status: str = Field(max_length=50)


class AgentPolicyDefaultsIn(_BriefingModel):
    enabled: bool
    approval_required: bool
    concurrency_limit: int | None = None


class AgentPolicyOverrideIn(_BriefingModel):
    agent_id: str = Field(min_length=1, max_length=200)
    enabled: bool
    approval_required: bool
    concurrency_limit: int | None = None


class AgentPolicyIn(_BriefingModel):
    defaults: AgentPolicyDefaultsIn
    overrides: list[AgentPolicyOverrideIn] = Field(default_factory=list)


class BriefingFactIn(_BriefingModel):
    id: str = Field(min_length=1, max_length=1000)
    source_type: str = Field(min_length=1, max_length=200)
    source_id: str = Field(min_length=1, max_length=1000)
    captured_at: str = Field(min_length=1, max_length=64)
    data: dict[str, Any]


class FactGroupIn(_BriefingModel):
    availability: FactAvailability
    items: list[BriefingFactIn] = Field(default_factory=list)


class BriefingFactsIn(_BriefingModel):
    tasks: FactGroupIn
    meetings: FactGroupIn
    action_proposals: FactGroupIn
    source_analyses: FactGroupIn
    agent_activity: FactGroupIn
    sales: FactGroupIn
    customers: FactGroupIn
    support: FactGroupIn
    finance: FactGroupIn
    vendors: FactGroupIn
    marketing: FactGroupIn
    product_design: FactGroupIn
    roi: FactGroupIn
    ai_quality: FactGroupIn
    strategic_notes: FactGroupIn


class ExecutiveBriefingRequest(_BriefingModel):
    schema_version: Literal["1.0"]
    job_id: str = Field(min_length=1, max_length=300)
    idempotency_key: str = Field(min_length=1, max_length=500)
    organization_id: str = Field(min_length=1, max_length=200)
    briefing_type: BriefingType
    period: BriefingPeriodIn
    requester: BriefingRequesterIn
    organization: BriefingOrganizationIn
    agents: list[BriefingAgentIn] = Field(default_factory=list)
    agent_policy: AgentPolicyIn
    facts: BriefingFactsIn
    generated_at: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _unique_fact_ids(self) -> "ExecutiveBriefingRequest":
        seen: set[str] = set()
        for group in BriefingFactsIn.model_fields:
            for fact in getattr(self.facts, group).items:
                if fact.id in seen:
                    raise ValueError("fact ids must be unique across the request")
                seen.add(fact.id)
        return self


class HeadlineMetricOut(_BriefingModel):
    key: str = Field(max_length=128)
    label: str = Field(max_length=300)
    value: str | float
    unit: BriefingUnit
    direction: Literal["UP", "DOWN", "FLAT", "UNKNOWN"]
    severity: BriefingSeverity
    source_refs: list[str]


class BriefingSectionItemOut(_BriefingModel):
    id: str = Field(max_length=200)
    label: str = Field(max_length=500)
    detail: str | None = Field(default=None, max_length=5_000)
    status: str | None = Field(default=None, max_length=100)
    severity: BriefingSeverity
    source_refs: list[str] = Field(min_length=1, max_length=100)
    value: str | float | None = None
    unit: BriefingUnit | None = None
    recommendation_only: bool
    proposal_id: str | None = None
    proposal_action: Literal["APPROVE", "RETRY"] | None = None


class BriefingSectionOut(_BriefingModel):
    id: str
    title: str = Field(max_length=300)
    kind: Literal["TEXT", "LIST", "AGENT_CARDS", "DECISION_CARDS", "METRIC_GRID", "PROGRESS", "DONUT"]
    availability: FactAvailability
    summary: str | None = Field(default=None, max_length=4_000)
    items: list[BriefingSectionItemOut] = Field(max_length=100)


class SourceReferenceOut(_BriefingModel):
    ref: str
    source_type: str
    source_id: str
    captured_at: str


class ExecutiveBriefingResponse(_BriefingModel):
    job_id: str
    briefing_type: BriefingType
    period: BriefingPeriodIn
    summary: str
    trajectory: Literal["POSITIVE", "NEUTRAL", "NEGATIVE", "UNKNOWN"]
    headline_metrics: list[HeadlineMetricOut] = Field(max_length=50)
    sections: list[BriefingSectionOut]
    source_refs: list[SourceReferenceOut] = Field(max_length=500)
    confidence: float = Field(ge=0, le=1)


# ---------------------------------------------------------------------------
# /ai/chat - AI Chat turn contract (Main Backend -> AI Backend)
# ---------------------------------------------------------------------------

ChatSenderType = Literal["USER", "AI", "SYSTEM"]
ChatDraftKind = Literal["TASK", "MEETING", "CRM_RECORD_UPDATE"]
ChatInputType = Literal["text", "choice", "email", "datetime", "number"]


class _ChatModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


class _ChatOutModel(BaseModel):
    """Response models forbid unknown fields: a result is an exact whitelist."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


def _iana(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("must be an IANA timezone") from exc
    return value


class ChatAgentIdentity(_ChatModel):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    type: str = Field(min_length=1, max_length=100)
    image_url: str | None = Field(default=None, max_length=2_000)


class ChatMessageIn(_ChatModel):
    id: str = Field(min_length=1, max_length=200)
    sender_type: ChatSenderType
    content: str = Field(max_length=20_000)
    created_at: str = Field(min_length=1, max_length=64)
    source_message_id: str | None = Field(default=None, max_length=200)
    agent: ChatAgentIdentity | None = None

    @field_validator("created_at")
    @classmethod
    def _instant(cls, value: str) -> str:
        _parse_instant(value)
        return value


class ChatCurrentMessageIn(_ChatModel):
    id: str = Field(min_length=1, max_length=200)
    sender_type: Literal["USER"]
    content: str = Field(min_length=1, max_length=20_000)
    created_at: str = Field(min_length=1, max_length=64)

    @field_validator("created_at")
    @classmethod
    def _instant(cls, value: str) -> str:
        _parse_instant(value)
        return value

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class ChatQuestionOption(_ChatOutModel):
    label: str = Field(min_length=1, max_length=200)
    value: str = Field(min_length=1, max_length=200)


class ChatClarificationQuestion(_ChatOutModel):
    id: str = Field(min_length=1, max_length=200)
    field: str = Field(min_length=1, max_length=100)
    question: str = Field(min_length=1, max_length=1_000)
    input_type: ChatInputType
    required: bool
    options: list[ChatQuestionOption] | None = Field(default=None, max_length=20)


class PendingChatQuestionIn(_ChatModel):
    """A question stored with an earlier draft; only read as context, so lenient."""

    id: str | None = Field(default=None, max_length=200)
    field: str | None = Field(default=None, max_length=100)
    question: str | None = Field(default=None, max_length=1_000)


class PendingChatDraftIn(_ChatModel):
    id: str = Field(min_length=1, max_length=200)
    kind: ChatDraftKind
    status: Literal["NEEDS_CLARIFICATION", "READY"]
    revision: int = Field(ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)
    questions: list[PendingChatQuestionIn] | None = Field(default=None, max_length=50)


class ChatConversationIn(_ChatModel):
    id: str = Field(min_length=1, max_length=200)
    title: str = Field(default="", max_length=500)
    selected_agent: ChatAgentIdentity


class ChatHistoryPageIn(_ChatModel):
    included: int = Field(ge=0)
    has_older: bool
    older_messages_cursor: str | None = Field(default=None, max_length=2_000)
    older_messages_path: str | None = Field(default=None, max_length=2_000)


class ChatContextIn(_ChatModel):
    effective_timezone: str = Field(min_length=1, max_length=100)
    language: str = Field(min_length=1, max_length=35)
    current_time: str = Field(min_length=1, max_length=64)

    @field_validator("effective_timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        return _iana(value)

    @field_validator("current_time")
    @classmethod
    def _instant(cls, value: str) -> str:
        _parse_instant(value)
        return value


class ChatRequesterIn(_ChatModel):
    """The organizer this turn is for. Required: Main Backend derives it from the
    persisted message sender (the authenticated JWT). Its `userId` is the only
    requester id sent to the customer/calendar/CRM context routes - never one from
    model output. `name` may be empty for a user without a first or last name."""

    user_id: str = Field(min_length=1, max_length=200)
    name: str = Field(max_length=200)


class AiChatTurnRequest(_ChatModel):
    schema_version: Literal["1.0"]
    turn_id: str = Field(min_length=1, max_length=300)
    idempotency_key: str = Field(min_length=1, max_length=500)
    organization_id: str = Field(min_length=1, max_length=200)
    requester: ChatRequesterIn
    conversation: ChatConversationIn
    message: ChatCurrentMessageIn
    recent_messages: list[ChatMessageIn] = Field(max_length=200)
    history_page: ChatHistoryPageIn
    pending_drafts: list[PendingChatDraftIn] = Field(default_factory=list, max_length=50)
    context: ChatContextIn

    @model_validator(mode="after")
    def _current_message_at_most_once(self) -> "AiChatTurnRequest":
        if sum(1 for m in self.recent_messages if m.id == self.message.id) > 1:
            raise ValueError("the current message must appear at most once in recentMessages")
        return self


class ChatReplyOut(_ChatOutModel):
    id: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=8_000)
    agent: ChatAgentIdentity

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reply content must not be blank")
        return value


class MessageResultOut(_ChatOutModel):
    type: Literal["MESSAGE"]


class ChatDraftOut(_ChatOutModel):
    id: str = Field(min_length=1, max_length=300)
    kind: ChatDraftKind
    payload: dict[str, Any]


class ClarificationResultOut(_ChatOutModel):
    type: Literal["CLARIFICATION"]
    draft: ChatDraftOut
    questions: list[ChatClarificationQuestion] = Field(min_length=1, max_length=10)


class TaskProposalPayloadOut(_ChatOutModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10_000)
    assigned_to_user_id: str | None = None
    department: Literal["SALES", "FINANCE", "OPERATIONS", "STRATEGY", "SUPPORT", "DESIGN", "MARKETING", "OTHER"] | None = None
    priority: Literal["LOW", "MEDIUM", "HIGH"] | None = None
    due_date: str | None = None
    estimated_duration_minutes: int | None = Field(default=None, ge=0)
    stakeholder_ids: list[str] | None = None
    dependencies: list[dict[str, Any]] | None = None
    required_attachments: list[dict[str, Any]] | None = None
    reminder: dict[str, Any] | None = None
    subtasks: list[dict[str, Any]] | None = None
    tags: list[str] | None = None
    # Main Backend customer id, only from a CRM search result the organizer confirmed.
    customer_id: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{24}$")

    @field_validator("due_date")
    @classmethod
    def _instant(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_instant(value)
        return value


class MeetingProposalPayloadOut(_ChatOutModel):
    platform: Literal["ZOOM", "GOOGLE_MEET"]
    title: str = Field(min_length=1, max_length=200)
    agenda: str | None = Field(default=None, max_length=2_000)
    starts_at: str
    duration_minutes: int | None = Field(default=None, ge=1, le=1_440)
    timezone: str
    invitees: list[str] | None = Field(default=None, max_length=100)
    reminder_minutes_before_start: int | None = Field(default=None, ge=0)
    send_bot: bool | None = None
    bot_name: str | None = Field(default=None, max_length=100)
    customer_id: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{24}$")

    @field_validator("starts_at")
    @classmethod
    def _instant(cls, value: str) -> str:
        _parse_instant(value)
        return value

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        return _iana(value)

    @field_validator("invitees")
    @classmethod
    def _emails(cls, value: list[str] | None) -> list[str] | None:
        if any("@" not in email or email != email.strip() for email in value or []):
            raise ValueError("invitees must be email addresses")
        return value


class TaskProposalResultOut(_ChatOutModel):
    type: Literal["TASK_PROPOSAL"]
    draft_id: str = Field(min_length=1, max_length=300)
    proposal: TaskProposalPayloadOut


class MeetingProposalResultOut(_ChatOutModel):
    type: Literal["MEETING_PROPOSAL"]
    draft_id: str = Field(min_length=1, max_length=300)
    proposal: MeetingProposalPayloadOut


class CrmRecordUpdatePayloadOut(_ChatOutModel):
    provider: Literal["HUBSPOT", "SALESFORCE"]
    object_type: str = Field(min_length=1, max_length=100)
    external_id: str = Field(min_length=1, max_length=200)
    properties: dict[str, Any] = Field(min_length=1, max_length=50)
    expected_provider_updated_at: str | None = None

    @field_validator("expected_provider_updated_at")
    @classmethod
    def _instant(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_instant(value)
        return value


class CrmRecordUpdateProposalResultOut(_ChatOutModel):
    type: Literal["CRM_RECORD_UPDATE_PROPOSAL"]
    draft_id: str = Field(min_length=1, max_length=200)
    proposal: CrmRecordUpdatePayloadOut


ChatTurnResult = Annotated[
    Union[MessageResultOut, ClarificationResultOut, TaskProposalResultOut, MeetingProposalResultOut, CrmRecordUpdateProposalResultOut],
    Field(discriminator="type"),
]


class ChatMemoryOut(_ChatOutModel):
    """A durable fact the organizer stated. Main Backend stores it as
    PENDING_REVIEW; only owner-approved memories are recalled later."""

    kind: Literal["CUSTOMER", "PREFERENCE", "MEETING", "COMMITMENT", "RESPONSIBILITY", "GOAL", "FINANCIAL_TARGET", "DECISION", "OPEN_ITEM"]
    content: str = Field(min_length=1, max_length=1_000)
    # Main Backend customer ids the organizer confirmed - never one the model wrote.
    contact_ids: list[Annotated[str, Field(pattern=r"^[a-fA-F0-9]{24}$")]] | None = Field(default=None, max_length=10)
    due_on: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class AiChatTurnResponse(_ChatOutModel):
    schema_version: Literal["1.0"]
    turn_id: str
    conversation_id: str
    in_reply_to_message_id: str
    reply: ChatReplyOut
    result: ChatTurnResult
    # Every draft of a turn that prepared several ("follow up with John, update his
    # CRM, schedule a meeting"); `result` is always `results[0]`. Absent for one.
    results: list[ChatTurnResult] | None = Field(default=None, min_length=2, max_length=6)
    memories: list[ChatMemoryOut] | None = Field(default=None, max_length=5)


class ChatErrorOut(BaseModel):
    code: str
    message: str
    retryable: bool
