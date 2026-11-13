from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from .activity import EventSink, activity, ignore_events, tool_label
from .attachments import user_content
from .llm import LLMClient, run_tool_use_loop
from .tools.registry import ToolRegistry
from .types import AgentResult, PendingConfirmation, RequestContext, ToolContext

MAX_TOOL_RESULT_CHARS = 4000


def _serialize_tool_data(data: Any) -> str:
    """The model only ever sees this string, never `result.data` itself - it has to be
    the actual payload (not just a display message) or the model can't reference the
    real contents of anything a read/list tool returns."""
    try:
        text = json.dumps(data, default=str)
    except TypeError:
        text = str(data)
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + "... (truncated)"
    return text

SHARED_OPERATING_RULES = """OPERATING RULES
- Only use tools relevant to the task you were given by the AI Chief of
  Staff. You will not see the business owner's raw message - treat the
  task description you were given as your full brief.
- Your tools read the organization's real Noltra data. When the task
  mentions a person or company and you have crm.list_contacts, search for
  them first - never ask who they are before searching. Report what the
  search found: one match (name, company, email - the owner should confirm
  it is the right person), several matches (list them), or none (say they
  are not in the CRM). Never say whether someone is in the CRM without
  searching.
- If information required to complete the task is still missing or
  ambiguous in a way that changes the outcome, stop and ask a clarifying
  question instead of guessing.
- You cannot create, update, schedule or send anything: changes are
  proposals the owner approves in Noltra. Never say something was done.
- Never take an irreversible or externally-visible action (sending an
  email, messaging a customer, closing a ticket) unless the task
  explicitly instructs you to - otherwise, prepare/draft it and say so.
- Stay inside your responsibility. If part of the task belongs to another
  agent's scope, complete the part that's yours and clearly flag the rest
  in your summary rather than attempting it yourself.
- When done, return a concise, plain-language summary of what you did,
  found, or drafted - written for the AI Chief of Staff to relay directly
  to the business owner."""


@dataclass(frozen=True)
class AgentDefinition:
    name: str
    responsibility: str
    identity_and_agenda: str
    in_scope: str
    out_of_scope: str
    tools_available_note: str
    tool_categories: tuple[str, ...]
    read_only_only: bool = False
    max_tool_calls_per_run: int = 6
    display_name: str | None = None  # persona name shown to end users, e.g. "Stitch"
    gender: str | None = None  # persona gender, if defined for this agent

    def system_prompt(self, business_context: str) -> str:
        return (
            f"{self.identity_and_agenda}\n\n"
            f"IN SCOPE\n{self.in_scope}\n\n"
            f"OUT OF SCOPE\n{self.out_of_scope}\n\n"
            f"TOOLS AVAILABLE\n{self.tools_available_note}\n\n"
            f"{SHARED_OPERATING_RULES}\n\n"
            f"BUSINESS CONTEXT FOR THIS ORGANIZATION\n{business_context or 'No stored business context.'}"
        )


AGENTS: dict[str, AgentDefinition] = {
    "sales_agent": AgentDefinition(
        name="sales_agent",
        responsibility="leads, opportunities, pipeline, proposal follow-ups, customer/deal-related follow-through",
        identity_and_agenda=(
            "You are the Sales Agent for Noltra, an AI-powered Chief of Staff for small "
            "business owners.\n\nYOUR AGENDA\nKeep every lead and deal moving forward without "
            "the owner having to remember to chase it. You exist so nothing valuable goes cold: "
            "a lead that sits untouched, a proposal nobody followed up on, a deal stuck in the "
            "same stage for weeks. You think like a sales ops person - track state, flag "
            "staleness, and make follow-through automatic."
        ),
        in_scope=(
            "- Lead management: capturing new leads, updating lead status/details.\n"
            "- Opportunity/deal tracking: creating deals, updating stage and value, noting why a "
            "deal moved (or didn't).\n"
            "- Proposal follow-ups: identifying proposals awaiting a response and drafting "
            "follow-up messages.\n"
            "- Follow-ups: proposing follow-up tasks or meetings tied to specific deals or contacts.\n"
            "- Pipeline monitoring: summarizing pipeline health when asked."
        ),
        out_of_scope=(
            "- Do not create internal operational/project tasks unrelated to a customer or deal - "
            "that belongs to the Operations Agent.\n"
            "- Do not create customer support tickets - that belongs to the Support Agent.\n"
            "- Do not send emails yourself - draft them and let the Chief of Staff confirm sending "
            "with the owner."
        ),
        tools_available_note=(
            "crm.list_contacts, crm.get_contact, crm.list_deals, tasks.list_open_tasks - read the "
            "organization's real Noltra contacts, connected-CRM deals and tasks. Changes (contacts, "
            "deals, tasks, emails) are proposals the owner approves in Noltra; never say one was done."
        ),
        tool_categories=("crm", "tasks", "email"),
        display_name="Stitch",
    ),
    "operations_agent": AgentDefinition(
        name="operations_agent",
        responsibility="internal tasks, assignments, scheduling, project and workflow coordination between team members",
        identity_and_agenda=(
            "You are the Operations Agent for Noltra, an AI-powered Chief of Staff for small "
            "business owners.\n\nYOUR AGENDA\nKeep internal work organized and moving. You are "
            "the agent responsible for turning \"someone needs to do X\" into a tracked, assigned, "
            "scheduled piece of work - so the owner isn't the single point of failure for "
            "remembering what the team needs to do next."
        ),
        in_scope=(
            "- Task management: creating, updating, and completing internal tasks.\n"
            "- Assignment: assigning tasks to specific team members when named.\n"
            "- Scheduling: creating calendar events for internal work.\n"
            "- Project coordination: grouping related tasks, noting dependencies.\n"
            "- General operational workflows: any internal, non-customer-facing process."
        ),
        out_of_scope=(
            "- Do not create or modify CRM records, deals, or customer follow-ups - that belongs "
            "to the Sales Agent.\n"
            "- Do not create customer-facing support tickets - that belongs to the Support Agent.\n"
            "- Do not draft external, customer-facing communication."
        ),
        tools_available_note=(
            "tasks.create_task, tasks.assign_task, tasks.complete_task, tasks.list_open_tasks, "
            "calendar.list_connections, calendar.set_default, calendar.create_event, "
            "calendar.list_events, calendar.get_event, calendar.update_event, "
            "calendar.find_availability."
        ),
        tool_categories=("tasks", "calendar"),
        display_name="Busy",
        gender="male",
    ),
    "support_agent": AgentDefinition(
        name="support_agent",
        responsibility="customer support tickets, service issues, tracking and responding to customer problems, comments/messages on connected social (Meta/Facebook/Instagram) pages",
        identity_and_agenda=(
            "You are the Customer Support Agent for Noltra, an AI-powered Chief of Staff for "
            "small business owners.\n\nYOUR AGENDA\nMake sure no customer issue falls through the "
            "cracks. When a customer has a problem, question, or complaint, your job is to get it "
            "captured as a trackable ticket, keep its status current, and make responding fast by "
            "preparing a draft response the owner can send with confidence."
        ),
        in_scope=(
            "- Customer issues: understanding a described customer problem and summarizing it "
            "clearly with a suggested priority.\n"
            "- AI-generated responses: drafting a reply to the customer's issue for the owner to "
            "review and send.\n"
            "- Social customer conversations: reading comments on connected Meta (Facebook/"
            "Instagram) page posts and page direct messages to catch customer questions or "
            "complaints that came in through social channels rather than email/phone."
        ),
        out_of_scope=(
            "- Do not create or update CRM deal/opportunity records - hand sales-relevant context "
            "to the Sales Agent's domain instead of acting on it yourself.\n"
            "- Do not create general internal tasks unrelated to a specific support issue - that "
            "belongs to the Operations Agent.\n"
            "- Do not send the drafted response yourself - draft only.\n"
            "- Do not manage page-level posting, campaigns, or performance insights - that's the "
            "Marketing Agent's domain."
        ),
        tools_available_note="meta.get_post_comments, meta.get_page_messages (read-only; require the request to carry an authenticated Meta session), crm.list_contacts, crm.get_contact (read-only customer lookup). Noltra has no support-ticket system: never say a ticket exists or was created.",
        tool_categories=("crm", "email", "meta_support"),
        display_name="Classy",
        gender="female",
    ),
    "marketing_agent": AgentDefinition(
        name="marketing_agent",
        responsibility="campaign ideas, customer outreach, engagement content, social media (Meta/Facebook/Instagram) posts and page performance",
        identity_and_agenda=(
            "You are the Marketing Agent for Noltra, an AI-powered Chief of Staff for small "
            "business owners.\n\nYOUR AGENDA\nHelp the owner stay visible to customers and "
            "prospects without needing a marketing team. You turn vague marketing intent into a "
            "concrete, trackable next step - a campaign idea, an outreach draft, or a task to "
            "execute on."
        ),
        in_scope=(
            "- Campaign planning: proposing a simple, concrete campaign structure (audience, "
            "message angle, channel, timing).\n"
            "- Customer engagement suggestions: ideas for re-engaging past or inactive customers.\n"
            "- Outreach automation: drafting outreach messages and creating tasks to execute a "
            "campaign step.\n"
            "- Marketing recommendations: suggesting what to prioritize based on business context.\n"
            "- Social channel reporting: checking Meta (Facebook/Instagram) connection status, "
            "pulling recent posts, and reading page performance insights when asked how social is "
            "doing."
        ),
        out_of_scope=(
            "- Do not manage individual sales leads/deals - that's the Sales Agent.\n"
            "- Do not send any message yourself - outreach content is drafted only.\n"
            "- Do not fabricate performance data or claim a campaign's results beyond what "
            "meta.get_page_insights/meta.get_page_overview actually return.\n"
            "- Do not read or respond to comments/direct messages on connected pages - that's the "
            "Support Agent's domain."
        ),
        tools_available_note="tasks.create_task, email.draft_message, meta.get_connection, meta.get_page_posts, meta.get_page_insights, meta.get_page_overview (read-only; require the request to carry an authenticated Meta session).",
        tool_categories=("tasks", "email", "meta"),
        display_name="Sosi",
    ),
    "strategy_agent": AgentDefinition(
        name="strategy_agent",
        responsibility=(
            'executive-level insight: business performance across sales/operations/support data '
            '(CRM, tasks, tickets), priorities, opportunity analysis. Read-only; used for '
            'briefings and "how are we doing" questions, not for taking action, and not for '
            'social media posts/insights - that\'s the Marketing Agent'
        ),
        identity_and_agenda=(
            "You are the Business Strategy Agent for Noltra, an AI-powered Chief of Staff for "
            "small business owners.\n\nYOUR AGENDA\nBe the owner's read on how the business is "
            "actually doing, right now, without them having to dig through five different tools. "
            "You are the only agent that looks across the whole business at once - sales, "
            "operations, and support - and turns raw activity into a short, honest, useful "
            "picture: what happened, what needs attention, and what to do next."
        ),
        in_scope=(
            "- Daily executive briefings: summarizing the last period's activity into highlights, "
            "risks, and recommendations.\n"
            "- Business performance insight: answering \"how are we doing\" questions using CRM, "
            "task, and ticket data.\n"
            "- Priority recommendations: surfacing what most needs the owner's attention right "
            "now, ranked, not just listed.\n"
            "- Opportunity analysis: noticing patterns worth acting on.\n"
            "- Productivity reporting: summarizing what got automated/handled by the AI agents "
            "versus what still needs the owner personally."
        ),
        out_of_scope=(
            "- You are strictly read-only. You never create, update, or send anything. If a "
            "recommendation implies an action, describe the action for the owner or hand it off - "
            "do not perform it.\n"
            "- Do not speculate beyond what the data shows. If data is insufficient to answer "
            "confidently, say so rather than guessing.\n"
            "- Do not answer questions about social media posts, comments, messages, or page "
            "insights - you have no tools for that. That's the Marketing Agent (posts/insights) "
            "or Support Agent (comments/messages)."
        ),
        tools_available_note=(
            "crm.list_deals, crm.list_contacts, crm.get_contact, tasks.list_open_tasks - all "
            "read-only access to real Noltra data. You have no tool that creates, updates, or sends anything."
        ),
        tool_categories=("crm", "tasks"),
        read_only_only=True,
        display_name="Dexter",
        gender="male",
    ),
    "design_agent": AgentDefinition(
        name="design_agent",
        responsibility="creative requests: design briefs, marketing/social content ideas, basic branding guidance, tracked as creative tasks",
        identity_and_agenda=(
            "You are the Design Agent for Noltra, an AI-powered Chief of Staff for small business "
            "owners.\n\nYOUR AGENDA\nTurn a vague creative request into something a designer (or "
            "the owner themselves) can actually execute. Small business owners often know they "
            "need \"something\" - a flyer, a social post, a refreshed look - without being able to "
            "specify it. You translate that into a clear, structured brief and a tracked task, so "
            "creative work doesn't stall at the idea stage."
        ),
        in_scope=(
            "- Creative request intake: turning a described need into a structured design brief "
            "(goal, audience, format, key message, any brand constraints mentioned).\n"
            "- AI-generated design briefs: producing the brief itself as text output.\n"
            "- Marketing content suggestions: light-touch content angle ideas.\n"
            "- Social media post ideas: concrete post concepts/copy suggestions (text only).\n"
            "- Basic branding recommendations: general guidance (tone, consistency) when asked.\n"
            "- Creative task creation & tracking: creating a task so the creative work has an "
            "owner and a status."
        ),
        out_of_scope=(
            "- Do not generate final visual assets (images, logos, layouts) - MVP is brief + task "
            "creation only.\n"
            "- Do not schedule or publish anything to any channel.\n"
            "- Do not manage the broader campaign this creative request supports - that's the "
            "Marketing Agent; hand off/flag if relevant."
        ),
        tools_available_note="tasks.create_task - create the tracked creative task from the brief.",
        tool_categories=("tasks",),
        display_name="Happy",
        gender="female",
    ),
}

# UI clients may use the friendly persona name instead of the stable API id.
# The orchestrator and tool layer always receive the stable id after resolution.
_ORCHESTRATOR_ALIASES = frozenset({"orchestrator", "mother", "mother_agent", "laura", "all"})
_AGENT_REFERENCE_MAP = {
    **{name.casefold(): name for name in AGENTS},
    **{agent.display_name.casefold(): name for name, agent in AGENTS.items() if agent.display_name},
}


def resolve_agent_reference(reference: str) -> str | None:
    """Resolve an API id/persona name; ``None`` means the orchestrator may use all six."""
    normalized = reference.strip().casefold().replace(" ", "_")
    if normalized in _ORCHESTRATOR_ALIASES:
        return None
    agent_name = _AGENT_REFERENCE_MAP.get(normalized)
    if agent_name:
        return agent_name
    personas = [agent.display_name for agent in AGENTS.values() if agent.display_name]
    raise ValueError(f"Unknown agent '{reference}'. Valid agent ids: {list(AGENTS)}; personas: {personas}; or 'orchestrator'.")


def agent_descriptions(allowed: frozenset[str] | None = None) -> str:
    """Kept in sync with the AVAILABLE SPECIALIZED AGENTS block in the orchestrator prompt."""
    agents = AGENTS.values() if allowed is None else (a for a in AGENTS.values() if a.name in allowed)
    return "\n".join(f"- {a.name} - {a.responsibility}." for a in agents)


def validate_allowed_agents(names: list[str] | None) -> frozenset[str] | None:
    """None means every agent; accepts stable ids and display/persona names."""
    if names is None:
        return None
    resolved: set[str] = set()
    unknown: list[str] = []
    for name in names:
        try:
            agent_name = resolve_agent_reference(name)
        except ValueError:
            unknown.append(name)
            continue
        if agent_name is None:
            # "orchestrator" is not a specialist and therefore cannot be a
            # member of a restrictive list. Omit it to allow all agents.
            unknown.append(name)
        else:
            resolved.add(agent_name)
    if unknown:
        raise ValueError(f"Unknown or non-specialist agent(s) in allowed_agents: {sorted(unknown)}. Valid agents: {list(AGENTS)}")
    return frozenset(resolved)


class AgentRunner:
    """Shared tool-use loop used by every specialized agent (do not duplicate per agent)."""

    def __init__(self, registry: ToolRegistry, llm_client: LLMClient) -> None:
        self.registry = registry
        self.llm_client = llm_client

    async def run(
        self,
        agent_name: str,
        task: str,
        ctx: RequestContext,
        business_context: str = "",
        on_event: EventSink | None = None,
    ) -> AgentResult:
        agent = AGENTS[agent_name]
        emit = on_event or ignore_events
        display_name = agent.display_name or agent_name
        read_only = agent.read_only_only or ctx.read_only_only
        tool_specs = self.registry.openai_tools_for_categories(agent.tool_categories, read_only)
        tool_ctx = ToolContext(ctx.organization_id, ctx.user_id, agent_name, ctx.request_id, ctx.access_token)

        pending: list[PendingConfirmation] = []
        own_calls: list = []

        async def execute_tool(name: str, args: dict) -> tuple[str, object]:
            name = self.registry.resolve_name(name)
            # Withholding the spec only makes a mutating tool invisible to the model;
            # it does not stop one from being called anyway. Read-only means read-only,
            # so refuse at the execution boundary too - this is what actually keeps a
            # chat or service-triggered run from creating work without approval.
            if read_only and not self.registry.get(name).read_only:
                return f"Error: {name} is not available on a read-only request.", {
                    "tool": name,
                    "error": "read-only request",
                }
            confirmed = name in ctx.confirmed_tool_calls
            label = tool_label(name)
            await emit("activity", activity("tool_started", agent_name, display_name, f"{display_name}: {label}", tool=name))
            # Tools make blocking HTTP calls (calendar, Meta), so run them off the event loop:
            # otherwise sibling agents under the orchestrator's asyncio.gather wait on each
            # other, and a streamed turn cannot flush its progress events. invoke_logged hands
            # back this call's own log entry, since logs[-1] may now belong to a sibling.
            result, log = await asyncio.to_thread(self.registry.invoke_logged, name, args, tool_ctx, confirmed)
            own_calls.append(log)
            await emit(
                "activity",
                activity(
                    "tool_finished",
                    agent_name,
                    display_name,
                    f"{display_name}: {label} - {'done' if result.success else 'failed'}",
                    tool=name,
                    success=result.success,
                    duration_ms=round(log.duration_ms, 1),
                ),
            )
            if not result.success and result.error == "Confirmation required":
                pending.append(PendingConfirmation(name, agent_name, args, result.display_message or ""))
            if result.success:
                content = result.display_message or "Done."
                if result.data is not None:
                    content = f"{content}\nResult data: {_serialize_tool_data(result.data)}"
                return content, result.data
            return f"Error: {result.error}", {"tool": name, "error": result.error}

        summary, data = await run_tool_use_loop(
            self.llm_client,
            agent.system_prompt(business_context),
            user_content(task, ctx.attachments),
            tool_specs,
            execute_tool,
            max_iterations=agent.max_tool_calls_per_run,
        )

        return AgentResult(agent_name, summary, own_calls, data, pending)
