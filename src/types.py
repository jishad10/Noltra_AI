from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Attachment:
    filename: str
    # Model content parts holding the file. Private, so kept out of repr() and logs.
    parts: tuple[dict[str, Any], ...] = field(repr=False)


@dataclass(frozen=True)
class RequestContext:
    organization_id: str
    user_id: str
    request_id: str
    confirmed_tool_calls: frozenset[str] = frozenset()
    access_token: str | None = None  # bearer JWT from the inbound request, if any
    allowed_agents: frozenset[str] | None = None  # None = every agent allowed (default)
    # Service-triggered analysis must never execute a task, meeting, CRM, or
    # provider side effect. It can use read-only tools and return/propose work.
    read_only_only: bool = False
    # Files uploaded with this chat turn; the orchestrator and every delegated agent see them.
    attachments: tuple[Attachment, ...] = ()


@dataclass
class ToolResult:
    success: bool
    data: Any = None
    error: str | None = None
    display_message: str | None = None


@dataclass
class ToolContext:
    organization_id: str
    user_id: str
    agent_name: str
    request_id: str
    access_token: str | None = None


@dataclass
class ToolCallLog:
    tool_name: str
    organization_id: str
    agent_name: str
    request_id: str
    input: dict[str, Any]
    success: bool
    duration_ms: float
    timestamp: str = field(default_factory=now_iso)


@dataclass
class PendingConfirmation:
    tool_name: str
    agent_name: str
    args: dict[str, Any]
    message: str


@dataclass
class AgentResult:
    agent_name: str
    summary: str
    tool_calls: list[ToolCallLog] = field(default_factory=list)
    data: list[Any] = field(default_factory=list)
    pending_confirmations: list[PendingConfirmation] = field(default_factory=list)


@dataclass
class OrchestratorResponse:
    request_id: str
    summary: str
    agent_results: list[AgentResult] = field(default_factory=list)
    pending_confirmations: list[PendingConfirmation] = field(default_factory=list)
    clarifying_question: str | None = None


@dataclass
class AgentRunLog:
    id: str
    organization_id: str
    agent_name: str
    triggering_input: str
    tool_calls: list[dict[str, Any]]
    started_at: str
    completed_at: str
    outcome_summary: str


@dataclass
class DailyBriefing:
    organization_id: str
    date: str
    summary: str
    highlights: list[dict[str, str]]
    recommendations: list[dict[str, Any]]
    metrics: list[dict[str, str | int]]
