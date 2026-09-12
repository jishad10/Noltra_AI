from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .agents import AGENTS
from .llm import LLMClient
from .memory import MemoryStore
from .tools.base import AgentTool
from .tools.registry import ToolRegistry
from .types import RequestContext

TASK_RISK_LEVELS = {"low", "medium", "high"}
CUSTOMER_RISK_LEVELS = {"low", "medium", "high", "critical"}

ANALYSIS_TOOL_NAME = "submit_call_analysis"

TASK_TYPES = (
    "zoom_meeting",
    "meeting",
    "regular_task",
    "reminder",
    "follow_up_email",
    "support_ticket",
    "crm_update",
)


@dataclass
class ExtractedTask:
    name: str
    type: str
    agent_name: str
    tool_name: str
    required_body: dict[str, Any] = field(default_factory=dict)
    risk_level: str | None = None


@dataclass
class SentimentAnalysis:
    positive: float
    neutral: float
    negative: float


@dataclass
class CustomerIntelligence:
    health_score: float
    risk_level: str


@dataclass
class PatternDetection:
    value_proposition: float
    pricing_objection: float
    budget_approval: float
    market_trends: float
    follow_up_requests: float


@dataclass
class RecordingAnalysisResult:
    request_id: str
    agents: list[str]
    tasks: list[ExtractedTask]
    sentiment_analysis: SentimentAnalysis
    customer_intelligence: CustomerIntelligence
    pattern_detection: PatternDetection


def _actionable_tools(registry: ToolRegistry) -> list[AgentTool]:
    """Tools a task can legitimately be proposed against: real, mutating, non-Meta tools.
    Meta tools are excluded because they're all read-only and unrelated to call/meeting follow-up."""
    return [t for t in registry.all_tools() if not t.read_only and t.category not in ("meta", "meta_support")]


def _tool_catalog_text(tools: list[AgentTool]) -> str:
    lines = []
    for t in tools:
        schema = t.json_schema()
        props = ", ".join(schema.get("properties", {}).keys()) or "none"
        required = ", ".join(schema.get("required", [])) or "none"
        lines.append(f"- {t.name} ({t.category}): {t.description} Fields: {props}. Required: {required}.")
    return "\n".join(lines)


def build_analysis_system_prompt(business_context: str, tools: list[AgentTool]) -> str:
    agent_lines = "\n".join(f"- {a.name} - {a.responsibility}." for a in AGENTS.values())
    return f"""You are Noltra's AI Chief of Staff, analyzing a phone call or meeting (including
Zoom) recording transcript on behalf of a small business owner.

YOUR JOB
Read the full transcript and produce a structured analysis only - you do not take any
action and you do not call any tool yourself. Your output is a proposal: the business
owner or the surrounding app decides whether to actually execute any task you surface.

AVAILABLE SPECIALIZED AGENTS
{agent_lines}

TASK EXTRACTION RULES
- Only propose a task if it maps to exactly one of the tools listed below, owned by the
  agent that actually has that tool. Never invent a tool, an action, or a field that
  isn't listed.
- `required_body` must be a complete, valid argument body for that exact tool - fill in
  every field the tool requires using only what was actually said in the transcript.
  Do not guess at values that were never mentioned; leave optional fields out instead
  of inventing them.
- Give each task a short, human-readable `name` (e.g. "Schedule meeting with Mahbubur")
  and a `type` that best describes it: {", ".join(TASK_TYPES)}.
- Set `risk_level` on a task only when that specific task carries real business risk
  (e.g. a stalled deal, an unresolved complaint, a churn signal) - omit it otherwise.
- If nothing concrete was discussed, return an empty tasks list rather than inventing one.

DATE AND TIME RULES
- Every `start_time`, `end_time`, and `due_date` value you output must be an absolute,
  strict ISO-8601 timestamp with a timezone offset or `Z` (e.g. "2026-09-15T15:00:00Z").
  Compute it from the "Occurred at" reference time below and the organization's
  timezone in the business context. Never output a relative phrase such as "tomorrow",
  "next week", or a bare time such as "3 PM".
- If you cannot determine an exact absolute date/time for a field with certainty, omit
  that field entirely rather than guessing. A human will be asked to clarify it instead.

TOOLS AVAILABLE (tool_name (category): description. Fields. Required.)
{_tool_catalog_text(tools)}

ANALYSIS RULES
- sentiment_analysis.score: positive/neutral/negative, each out of 100, reflecting the
  overall tone of the conversation. They do not need to sum to exactly 100.
- customer_intelligence: health_score out of 100 (higher = healthier relationship) and
  an overall risk_level for this customer/account.
- pattern_detection: a score out of 100 for how strongly each of value_proposition,
  pricing_objection, budget_approval, market_trends, and follow_up_requests showed up
  in the conversation.
- Base every score strictly on what's actually in the transcript - do not fabricate
  signals that aren't there; use low scores when a signal is simply absent.

BUSINESS CONTEXT FOR THIS ORGANIZATION
{business_context or "No stored business context."}

Call `{ANALYSIS_TOOL_NAME}` exactly once with the complete analysis."""


def build_analysis_tool_spec(agent_names: list[str], tools: list[AgentTool]) -> dict:
    tool_names = [t.name for t in tools]
    return {
        "type": "function",
        "function": {
            "name": ANALYSIS_TOOL_NAME,
            "description": (
                "Submit the complete structured analysis of this call/meeting transcript. Call "
                "this exactly once, after reading the full transcript, with every field filled in."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "agents": {
                        "type": "array",
                        "items": {"type": "string", "enum": agent_names},
                        "description": "Specialized agents whose domain is relevant to something discussed in this transcript.",
                    },
                    "tasks": {
                        "type": "array",
                        "description": (
                            "Concrete follow-up actions extracted from the transcript. This only "
                            "proposes tasks; it does not execute them."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "Short human-readable task name, e.g. 'Schedule meeting with Mahbubur'"},
                                "type": {"type": "string", "enum": list(TASK_TYPES)},
                                "agent_name": {"type": "string", "enum": agent_names, "description": "Which agent owns this task"},
                                "tool_name": {"type": "string", "enum": tool_names, "description": "The exact registered tool this task will be executed with"},
                                "required_body": {"type": "object", "description": "A complete, valid argument body for the chosen tool_name, ready to POST."},
                                "risk_level": {"type": "string", "enum": sorted(TASK_RISK_LEVELS), "description": "Only set if this specific task carries real business risk."},
                            },
                            "required": ["name", "type", "agent_name", "tool_name", "required_body"],
                            "additionalProperties": False,
                        },
                    },
                    "sentiment_analysis": {
                        "type": "object",
                        "properties": {
                            "score": {
                                "type": "object",
                                "properties": {
                                    "positive": {"type": "number", "minimum": 0, "maximum": 100},
                                    "neutral": {"type": "number", "minimum": 0, "maximum": 100},
                                    "negative": {"type": "number", "minimum": 0, "maximum": 100},
                                },
                                "required": ["positive", "neutral", "negative"],
                                "additionalProperties": False,
                            }
                        },
                        "required": ["score"],
                        "additionalProperties": False,
                    },
                    "customer_intelligence": {
                        "type": "object",
                        "properties": {
                            "health_score": {"type": "number", "minimum": 0, "maximum": 100},
                            "risk_level": {"type": "string", "enum": sorted(CUSTOMER_RISK_LEVELS)},
                        },
                        "required": ["health_score", "risk_level"],
                        "additionalProperties": False,
                    },
                    "pattern_detection": {
                        "type": "object",
                        "properties": {
                            "value_proposition": {"type": "number", "minimum": 0, "maximum": 100},
                            "pricing_objection": {"type": "number", "minimum": 0, "maximum": 100},
                            "budget_approval": {"type": "number", "minimum": 0, "maximum": 100},
                            "market_trends": {"type": "number", "minimum": 0, "maximum": 100},
                            "follow_up_requests": {"type": "number", "minimum": 0, "maximum": 100},
                        },
                        "required": ["value_proposition", "pricing_objection", "budget_approval", "market_trends", "follow_up_requests"],
                        "additionalProperties": False,
                    },
                },
                "required": ["agents", "tasks", "sentiment_analysis", "customer_intelligence", "pattern_detection"],
                "additionalProperties": False,
            },
        },
    }


def _clamp(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(100.0, number))


class RecordingAnalyzer:
    """Analyzes a call/meeting transcript into a structured report. Unlike Orchestrator,
    this never executes tools - it only proposes tasks with a body already validated
    against the real tool's schema, ready for the caller to review and POST separately."""

    def __init__(self, registry: ToolRegistry, llm_client: LLMClient, memory: MemoryStore | None = None) -> None:
        self.registry = registry
        self.llm_client = llm_client
        self.memory = memory

    async def analyze(
        self,
        transcript: str,
        source: str,
        ctx: RequestContext,
        participants: list[str] | None = None,
        occurred_at: str | None = None,
        business_context: str | None = None,
    ) -> RecordingAnalysisResult:
        text = " ".join(transcript.strip().split())
        if business_context is None:
            business_context = self.memory.get_relevant_context(ctx.organization_id, text) if self.memory else ""
        tools = _actionable_tools(self.registry)
        system = build_analysis_system_prompt(business_context, tools)

        header_bits = [f"Source: {source}"]
        if participants:
            header_bits.append(f"Participants: {', '.join(participants)}")
        if occurred_at:
            header_bits.append(f"Occurred at: {occurred_at}")
        user_message = "\n".join(header_bits) + f"\n\nTranscript:\n{text}"

        tool_spec = build_analysis_tool_spec(list(AGENTS.keys()), tools)
        turn = await self.llm_client.complete(
            system=system,
            messages=[{"role": "user", "content": user_message}],
            tools=[tool_spec],
            force_tool=ANALYSIS_TOOL_NAME,
        )
        if not turn.tool_calls:
            raise RuntimeError("The model did not return a structured call analysis.")

        return self._build_result(ctx.request_id, turn.tool_calls[0].arguments, tools)

    def _build_result(self, request_id: str, payload: dict[str, Any], tools: list[AgentTool]) -> RecordingAnalysisResult:
        by_name = {t.name: t for t in tools}
        agents_out = [a for a in payload.get("agents", []) if a in AGENTS]

        tasks_out: list[ExtractedTask] = []
        for raw in payload.get("tasks", []):
            tool_name = raw.get("tool_name")
            agent_name = raw.get("agent_name")
            tool = by_name.get(tool_name)
            agent = AGENTS.get(agent_name)
            if not tool or not agent or tool.category not in agent.tool_categories:
                continue  # not a real, in-scope tool/agent combination - drop rather than surface an invalid task
            clean_body, error = tool.validate(raw.get("required_body") or {})
            if error:
                continue  # required_body didn't satisfy the tool's own schema - drop rather than surface a broken POST body
            risk_level = raw.get("risk_level")
            tasks_out.append(
                ExtractedTask(
                    name=raw.get("name", ""),
                    type=raw.get("type") or "regular_task",
                    agent_name=agent_name,
                    tool_name=tool_name,
                    required_body=clean_body or {},
                    risk_level=risk_level if risk_level in TASK_RISK_LEVELS else None,
                )
            )

        sentiment = payload.get("sentiment_analysis", {}).get("score", {})
        sentiment_out = SentimentAnalysis(
            positive=_clamp(sentiment.get("positive")),
            neutral=_clamp(sentiment.get("neutral")),
            negative=_clamp(sentiment.get("negative")),
        )

        ci = payload.get("customer_intelligence", {})
        ci_risk = ci.get("risk_level")
        customer_intelligence_out = CustomerIntelligence(
            health_score=_clamp(ci.get("health_score")),
            risk_level=ci_risk if ci_risk in CUSTOMER_RISK_LEVELS else "medium",
        )

        pd = payload.get("pattern_detection", {})
        pattern_detection_out = PatternDetection(
            value_proposition=_clamp(pd.get("value_proposition")),
            pricing_objection=_clamp(pd.get("pricing_objection")),
            budget_approval=_clamp(pd.get("budget_approval")),
            market_trends=_clamp(pd.get("market_trends")),
            follow_up_requests=_clamp(pd.get("follow_up_requests")),
        )

        return RecordingAnalysisResult(
            request_id=request_id,
            agents=agents_out,
            tasks=tasks_out,
            sentiment_analysis=sentiment_out,
            customer_intelligence=customer_intelligence_out,
            pattern_detection=pattern_detection_out,
        )
