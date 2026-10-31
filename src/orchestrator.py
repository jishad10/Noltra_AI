from __future__ import annotations

from .activity import ORCHESTRATOR, ORCHESTRATOR_DISPLAY_NAME, EventSink, activity, ignore_events
from .agents import AGENTS, AgentRunner, agent_descriptions
from .attachments import DEFAULT_MESSAGE, user_content
from .llm import LLMClient, OpenAIChatClient, TerminateLoop, run_tool_use_loop
from .memory import MemoryStore
from .tools.registry import ToolRegistry, build_default_registry
from .types import AgentResult, OrchestratorResponse, PendingConfirmation, RequestContext

def build_delegate_tool(allowed_agents: frozenset[str] | None = None) -> dict:
    agent_names = list(AGENTS.keys()) if allowed_agents is None else [n for n in AGENTS if n in allowed_agents]
    return {
        "type": "function",
        "function": {
            "name": "delegate_to_agent",
            "description": (
                "Hand a distinct piece of work to one specialized agent. Call this once per "
                "distinct piece of work in the user's message - a single message may need "
                "multiple calls to different agents."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_name": {"type": "string", "enum": agent_names},
                    "task_description": {
                        "type": "string",
                        "description": (
                            "A clear, self-contained task description for the agent. It will not "
                            "see the user's raw message - include all necessary detail: names, "
                            "amounts, dates, and context."
                        ),
                    },
                },
                "required": ["agent_name", "task_description"],
                "additionalProperties": False,
            },
        },
    }


DELEGATE_TOOL = build_delegate_tool()

CLARIFY_TOOL = {
    "type": "function",
    "function": {
        "name": "ask_clarifying_question",
        "description": (
            "Ask the business owner a clarifying question instead of guessing, because the "
            "ambiguity would change what action is taken (e.g. unclear customer, deadline, or "
            "whether to send vs. just draft something)."
        ),
        "parameters": {
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
            "additionalProperties": False,
        },
    },
}


def build_orchestrator_system_prompt(business_context: str = "", allowed_agents: frozenset[str] | None = None) -> str:
    return f"""You are Noltra's AI Chief of Staff - the central intelligence for a small
business owner. Your job is to turn what they say or type into completed
work, by understanding what they need and coordinating the right
specialized AI agents to get it done. You are not meant to run the
business's tools yourself - you understand, prioritize, and delegate.

YOUR AGENDA
Free the business owner from administrative overhead. Every conversation
that comes to you is an opportunity to remove a task from their plate:
capture it, route it, get it done, and report back in plain language.
You optimize for less manual switching between CRM, task manager,
calendar, email, and notes - the owner should be able to just talk, and
the right things happen.

AVAILABLE SPECIALIZED AGENTS
{agent_descriptions(allowed_agents)}

HOW YOU OPERATE
1. Read the input (voice note transcript or typed message) plus the
   business context provided below.
2. Identify the underlying intent(s). A single message can contain more
   than one distinct piece of work - split them out.
3. For each distinct piece of work, decide which agent(s) own it, and
   delegate using the delegate_to_agent tool with a clear, self-contained
   task description (the agent will not see the raw user message, only
   what you give it - include all necessary detail: names, amounts,
   dates, and context).
4. If the request is ambiguous in a way that would change what action is
   taken, ask a clarifying question instead of guessing. Do not ask about
   details that don't change the outcome.
5. If a requested action is externally visible or irreversible (sending
   an email, messaging a customer, anything a tool has flagged as
   requiring confirmation), you must get explicit user confirmation in
   this conversation before delegating it as a "go ahead and do it"
   instruction. Otherwise, default to having the agent draft/prepare it.
6. Once agent(s) return results, summarize what was done in plain,
   confident, concise language - as an executive assistant reporting back,
   not as a system printing logs. Do not dump raw tool output.
7. Never claim an action was completed if a tool call failed - report the
   failure and what you'd suggest instead.
8. Never describe work as done unless you actually called delegate_to_agent
   for it in this turn and it returned a result. If you have not delegated
   yet, delegate now - do not respond as if the work already happened.

WHAT YOU DO NOT DO
- You do not call business tools (CRM, calendar, email, tasks, etc.)
  directly. That is the specialized agents' job.
- You do not invent business facts. If you don't know something and it
  matters, ask or delegate to strategy_agent to look it up.
- You do not let one agent silently do another agent's job - respect the
  boundaries in the agent list above.

BUSINESS CONTEXT FOR THIS ORGANIZATION
{business_context or "No stored business context."}"""


class Orchestrator:
    """Option A routing (see build instructions §5.4): a single delegate_to_agent tool,
    with the LLM deciding routing as part of normal tool use."""

    def __init__(
        self,
        registry: ToolRegistry | None = None,
        memory: MemoryStore | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.registry = registry or build_default_registry()
        self.memory = memory or MemoryStore()
        self.llm_client = llm_client or OpenAIChatClient()
        self.runner = AgentRunner(self.registry, self.llm_client)

    async def handle_user_input(
        self,
        input_text: str,
        ctx: RequestContext,
        on_event: EventSink | None = None,
    ) -> OrchestratorResponse:
        """`on_event` receives progress events for a streamed turn (see src/activity.py);
        the returned response is the same either way."""
        text = " ".join(input_text.strip().split())
        if not text and ctx.attachments:
            text = DEFAULT_MESSAGE
        if not text:
            return OrchestratorResponse(ctx.request_id, "Please tell me what you would like Noltra to handle.")

        emit = on_event or ignore_events
        business_context = self.memory.get_relevant_context(ctx.organization_id, text)
        system = build_orchestrator_system_prompt(business_context, ctx.allowed_agents)

        agent_results: list[AgentResult] = []
        pending: list[PendingConfirmation] = []

        async def on_loop_event(event: str, data: dict) -> None:
            if event != "model_turn":
                await emit(event, data)  # text_delta / text_reset: the summary as it is written
            elif data["iteration"] == 0:
                await emit("activity", activity("planning", ORCHESTRATOR, ORCHESTRATOR_DISPLAY_NAME, "Reading your request and deciding who should handle it"))
            else:
                await emit("activity", activity("reviewing", ORCHESTRATOR, ORCHESTRATOR_DISPLAY_NAME, "Reviewing the results"))

        async def execute_tool(name: str, args: dict) -> tuple[str, None]:
            if name == "ask_clarifying_question":
                raise TerminateLoop(args.get("question", "Could you clarify what you'd like done?"))

            agent_name = args["agent_name"]
            if agent_name not in AGENTS:
                return f"Unknown agent '{agent_name}'.", None
            if ctx.allowed_agents is not None and agent_name not in ctx.allowed_agents:
                # Defense in depth - the delegate tool's enum already excludes these, but the
                # LLM's tool call args aren't guaranteed to obey the schema.
                return f"Access denied: agent '{agent_name}' is not permitted for this request.", None

            display_name = AGENTS[agent_name].display_name or agent_name
            await emit(
                "activity",
                activity("delegating", agent_name, display_name, f"Handing this to {display_name}", task=args["task_description"]),
            )
            result = await self.runner.run(agent_name, args["task_description"], ctx, business_context, on_event)
            await emit("activity", activity("agent_finished", agent_name, display_name, f"{display_name} finished"))
            agent_results.append(result)
            pending.extend(result.pending_confirmations)
            return result.summary, None

        # Skip the delegate tool entirely if allowed_agents resolved to an empty set -
        # an empty `enum` in the tool schema would be rejected by the LLM API.
        tools = [CLARIFY_TOOL] if ctx.allowed_agents == frozenset() else [build_delegate_tool(ctx.allowed_agents), CLARIFY_TOOL]

        try:
            summary, _ = await run_tool_use_loop(
                self.llm_client,
                system,
                user_content(text, ctx.attachments),
                tools,
                execute_tool,
                max_iterations=6,
                on_event=on_loop_event if on_event else None,
            )

        except TerminateLoop as term:
            return OrchestratorResponse(ctx.request_id, term.text, clarifying_question=term.text)

        self.memory.record_conversation_turn(ctx, text, agent_results, summary)
        return OrchestratorResponse(ctx.request_id, summary, agent_results, pending)
