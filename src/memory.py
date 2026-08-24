from __future__ import annotations

from collections import defaultdict
from .types import AgentResult, AgentRunLog, RequestContext, ToolCallLog, now_iso


class MemoryStore:
    """Replaceable persistence boundary; this implementation is process-local."""

    def __init__(self) -> None:
        self.conversations: dict[str, list[dict]] = defaultdict(list)
        self.entity_facts: dict[str, list[dict]] = defaultdict(list)
        self.agent_runs: list[AgentRunLog] = []
        self.tool_calls: list[ToolCallLog] = []

    def get_relevant_context(self, org_id: str, current_input: str) -> str:
        terms = set(current_input.lower().split())
        facts = [f["fact"] for f in self.entity_facts[org_id] if not terms or any(t in f["fact"].lower() for t in terms)]
        turns = self.conversations[org_id][-5:]
        lines = [f"Business facts: {f}" for f in facts[-10:]]
        lines += [f"Recent: {t['summary']}" for t in turns]
        return "\n".join(lines)[:6000] or "No stored business context."

    def record_conversation_turn(self, ctx: RequestContext, input_text: str, results: list[AgentResult], summary: str) -> None:
        self.conversations[ctx.organization_id].append({"input": input_text, "summary": summary, "timestamp": now_iso(), "agents": [r.agent_name for r in results]})
        for result in results:
            self.agent_runs.append(AgentRunLog(ctx.request_id + ":" + result.agent_name, ctx.organization_id, result.agent_name, input_text, [{"toolName": c.tool_name, "success": c.success, "timestamp": c.timestamp} for c in result.tool_calls], result.tool_calls[0].timestamp if result.tool_calls else now_iso(), now_iso(), result.summary))
            self.tool_calls.extend(result.tool_calls)

    def upsert_entity_fact(self, org_id: str, entity_type: str, entity_id: str, fact: str) -> None:
        self.entity_facts[org_id] = [f for f in self.entity_facts[org_id] if not (f["type"] == entity_type and f["id"] == entity_id and f["fact"] == fact)]
        self.entity_facts[org_id].append({"type": entity_type, "id": entity_id, "fact": fact, "timestamp": now_iso()})

    def activity_since(self, org_id: str, since_iso: str) -> list[AgentRunLog]:
        return [r for r in self.agent_runs if r.organization_id == org_id and r.completed_at >= since_iso]

    def list_conversations(self, org_id: str, limit: int = 20) -> list[dict]:
        return self.conversations[org_id][-limit:][::-1]

    def list_entity_facts(self, org_id: str) -> list[dict]:
        return list(self.entity_facts[org_id])

    def list_agent_runs(self, org_id: str, limit: int = 50) -> list[AgentRunLog]:
        return [r for r in self.agent_runs if r.organization_id == org_id][-limit:][::-1]

    def list_tool_calls(self, org_id: str, limit: int = 100) -> list[ToolCallLog]:
        return [c for c in self.tool_calls if c.organization_id == org_id][-limit:][::-1]
