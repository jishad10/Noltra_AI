from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .agents import AGENTS
from .llm import LLMClient
from .memory import MemoryStore
from .tools.registry import ToolRegistry
from .types import DailyBriefing, ToolContext

SUBMIT_BRIEFING_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_briefing",
        "description": "Submit the finished executive briefing.",
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "One or two sentence executive summary"},
                "highlights": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "category": {"type": "string"},
                            "text": {"type": "string"},
                        },
                        "required": ["category", "text"],
                        
                        "additionalProperties": False,
                    },
                },
                "recommendations": {
                    "type": "array",
                    "description": "2-4 concrete next actions",
                    "items": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["summary", "highlights", "recommendations"],
            "additionalProperties": False,
        },
    },
}


def _gather_data_digest(org_id: str, registry: ToolRegistry) -> tuple[str, dict]:
    sys_ctx = ToolContext(org_id, "system", "strategy_agent", "briefing")
    deals = registry.invoke("crm.list_deals", {}, sys_ctx).data or []
    tasks = registry.invoke("tasks.list_open_tasks", {}, sys_ctx).data or []
    tickets = registry.invoke("support.list_tickets", {}, sys_ctx).data or []
    open_tickets = [t for t in tickets if t.get("status") != "resolved"]
    stalled_deals = [d for d in deals if d.get("stage") not in ("won", "lost")]

    digest = (
        f"Open tasks: {len(tasks)}\n"
        f"Open/unresolved support tickets: {len(open_tickets)}\n"
        f"Active (non-closed) deals: {len(stalled_deals)} of {len(deals)} total\n"
        f"Deal stages: {', '.join(sorted({d.get('stage', 'unknown') for d in deals})) or 'none'}"
    )
    counts = {
        "open_tasks": len(tasks),
        "open_tickets": len(open_tickets),
        "active_deals": len(stalled_deals),
        "total_deals": len(deals),
    }
    return digest, counts


async def generate_daily_briefing(
    org_id: str,
    registry: ToolRegistry,
    memory: MemoryStore,
    llm_client: LLMClient | None = None,
    date: str | None = None,
    hours: int = 24,
) -> DailyBriefing:
    date = date or datetime.now(timezone.utc).date().isoformat()
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    runs = memory.activity_since(org_id, since)

    digest, counts = _gather_data_digest(org_id, registry)
    metrics = [
        {"label": "Agent runs", "value": len(runs)},
        {"label": "Tool calls", "value": sum(len(r.tool_calls) for r in runs)},
        {"label": "Open tasks", "value": counts["open_tasks"]},
        {"label": "Open tickets", "value": counts["open_tickets"]},
        {"label": "Active deals", "value": counts["active_deals"]},
    ]

    if llm_client is not None:
        try:
            recent = "\n".join(f"- [{r.agent_name}] {r.outcome_summary}" for r in runs[-15:]) or "No agent activity recorded."
            task = (
                f"Business context for date {date} (last {hours}h):\n{digest}\n\n"
                f"Recent agent activity:\n{recent}\n\n"
                "Summarize what happened, flag what needs attention (stalled deals, overdue "
                "tasks, unresolved tickets), and recommend 2-4 concrete next actions. Submit "
                "your answer via submit_briefing."
            )
            turn = await llm_client.complete(
                system=AGENTS["strategy_agent"].system_prompt("Daily executive briefing mode."),
                messages=[{"role": "user", "content": task}],
                tools=[SUBMIT_BRIEFING_TOOL],
                force_tool="submit_briefing",
            )
            if turn.tool_calls:
                payload = turn.tool_calls[0].arguments
                return DailyBriefing(
                    organization_id=org_id,
                    date=date,
                    summary=payload.get("summary", ""),
                    highlights=payload.get("highlights", []),
                    recommendations=payload.get("recommendations", [])[:4],
                    metrics=metrics,
                )
        except Exception:
            pass  # fall through to the deterministic briefing below

    highlights = [{"category": r.agent_name, "text": r.outcome_summary} for r in runs[-10:]]
    recommendations = []
    if not runs:
        recommendations.append({"text": "Review priorities and create the first operating tasks for today."})
    if counts["open_tickets"]:
        recommendations.append({"text": f"Review {counts['open_tickets']} open support ticket(s)."})
    if counts["active_deals"]:
        recommendations.append({"text": f"Check in on {counts['active_deals']} active deal(s) still in the pipeline."})
    if not recommendations:
        recommendations.append({"text": "No urgent items - business looks steady."})

    return DailyBriefing(
        organization_id=org_id,
        date=date,
        summary=f"Noltra recorded {len(runs)} agent run(s) in the last {hours} hours.",
        highlights=highlights,
        recommendations=recommendations[:4],
        metrics=metrics,
    )
