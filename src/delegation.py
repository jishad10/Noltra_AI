"""Laura delegating to Noltra's specialist agents during a chat turn.

`ask_specialist_agent(agent, brief)` runs one specialist (Sales, Operations,
Support, Marketing, Strategy, Design) on a focused brief with its own tools,
read-only and as the organizer (their forwarded token), and returns what it
found. Laura folds the findings into her answer and prepares any drafts
herself, so every change still goes through the organizer's approval.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

from .agents import AGENTS, AgentRunner
from .types import RequestContext

logger = logging.getLogger(__name__)

DELEGATE_TOOL = "ask_specialist_agent"
SPECIALISTS = {
    "SALES": "sales_agent",
    "OPERATIONS": "operations_agent",
    "SUPPORT": "support_agent",
    "MARKETING": "marketing_agent",
    "STRATEGY": "strategy_agent",
    "DESIGN": "design_agent",
}
_TIMEOUT_SECONDS = 40.0
# Time kept back for the model's final answer after a specialist returns.
_RESERVE_SECONDS = 6.0
_MIN_RUN_SECONDS = 4.0
_MAX_PER_TURN = 2
_MAX_BRIEF_CHARS = 2_000
_MAX_FINDINGS_CHARS = 4_000

Delegate = Callable[[dict[str, Any]], Awaitable[str]]


def _roles() -> str:
    lines = []
    for key, name in SPECIALISTS.items():
        agent = AGENTS.get(name)
        if agent:
            lines.append(f"{key} ({agent.display_name or name}): {agent.responsibility}")
    return "; ".join(lines)


DELEGATE_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": DELEGATE_TOOL,
        "description": (
            "Hand a focused brief to one of Noltra's specialist AI agents and get back what it found, using its own tools on the "
            "organizer's live data (read-only; it never creates or sends anything). Use it when a request needs a specialist's "
            "analysis - e.g. SALES for pipeline/deal follow-ups, SUPPORT for customer issues, MARKETING for campaigns and outreach, "
            "OPERATIONS for workload and scheduling, STRATEGY for priorities and performance, DESIGN for creative briefs. "
            f"Agents: {_roles()}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": list(SPECIALISTS)},
                "brief": {
                    "type": "string",
                    "description": "What the agent should find out or prepare, with every name, date and figure it needs - it does not see the conversation.",
                },
            },
            "required": ["agent", "brief"],
        },
    },
}

DELEGATION_RULES = """
- ask_specialist_agent: you lead a team of specialist agents. When a request needs a specialist's analysis (pipeline review, a customer issue, a campaign idea, workload, priorities, a creative brief), hand the specialist a complete brief and use what it reports. Several specialists may work on one request. Credit them by name in the reply ("Stitch, your Sales agent, found ..."). Specialists only read and analyze: you still prepare every task, meeting, email or CRM update yourself as drafts for the organizer's approval, and you never repeat a specialist's claim that something was done."""


class _TurnDelegate:
    """Callable delegate for one chat turn. `deadline` (event-loop time) is set by
    the chat loop, so a specialist never outlives the turn it serves."""

    def __init__(self, run: Callable[[dict[str, Any], float], Awaitable[str]]) -> None:
        self._run = run
        self.deadline: float | None = None
        self.used = 0

    async def __call__(self, args: dict[str, Any]) -> str:
        remaining = _TIMEOUT_SECONDS
        if self.deadline is not None:
            remaining = min(remaining, self.deadline - asyncio.get_running_loop().time() - _RESERVE_SECONDS)
        if self.used >= _MAX_PER_TURN:
            return json.dumps({"error": f"At most {_MAX_PER_TURN} specialist briefs per message. Answer with what you have."})
        if remaining < _MIN_RUN_SECONDS:
            return json.dumps({"error": "There is no time left in this turn for a specialist. Answer with what you already know."})
        self.used += 1
        return await self._run(args, remaining)


def make_delegate(runner: AgentRunner, organization_id: str, user_id: str, access_token: str, request_id: str) -> _TurnDelegate:
    """A delegate bound to one turn's organizer, read-only."""

    async def delegate(args: dict[str, Any], timeout: float) -> str:
        key = str(args.get("agent") or "").strip().upper()
        brief = " ".join(str(args.get("brief") or "").split())[:_MAX_BRIEF_CHARS]
        agent_name = SPECIALISTS.get(key)
        if agent_name is None or agent_name not in AGENTS:
            return json.dumps({"error": f"Unknown specialist. Use one of {list(SPECIALISTS)}."})
        if not brief:
            return json.dumps({"error": "Give the specialist a brief: what to find out, with the names and dates it needs."})
        agent = AGENTS[agent_name]
        ctx = RequestContext(
            organization_id=organization_id,
            user_id=user_id,
            request_id=f"{request_id}:delegate:{agent_name}",
            access_token=access_token,
            read_only_only=True,
        )
        try:
            result = await asyncio.wait_for(runner.run(agent_name, brief, ctx), timeout=timeout)
        except asyncio.TimeoutError:
            return json.dumps({"agent": agent.display_name or agent_name, "error": "The specialist ran out of time. Answer with what you already know."})
        except Exception as exc:  # a specialist failure must not fail the organizer's turn
            logger.warning("Specialist delegation failed: agent=%s error=%s", agent_name, type(exc).__name__)
            return json.dumps({"agent": agent.display_name or agent_name, "error": "The specialist could not complete the brief right now."})
        return json.dumps(
            {
                "agent": agent.display_name or agent_name,
                "role": key,
                "findings": (result.summary or "")[:_MAX_FINDINGS_CHARS],
                "toolsUsed": sorted({log.tool_name for log in result.tool_calls})[:10],
                "rule": "These are the specialist's findings from live data. Prepare any resulting work yourself as drafts; never say the specialist already did it.",
            },
            ensure_ascii=False,
        )

    return _TurnDelegate(delegate)
