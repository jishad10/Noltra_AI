# Noltra — AI Agent System — Build Instructions

> Scope note: This document covers **only the AI agent layer** of Noltra (the
> "AI Chief of Staff" + specialized AI workforce + tool/API integration
> framework). It intentionally excludes the public website, auth/org
> management, billing, and general SaaS scaffolding. Build this as a
> self-contained service/module that a larger app can call into.

---

## 1. What You're Building

An AI orchestration system with:

1. **AI Chief of Staff (Orchestrator)** — the single entry point that receives
   user input (text or transcribed voice), understands intent, extracts
   tasks, decides which specialized agent(s) should act, and coordinates
   their execution.
2. **Specialized Agents** — Sales, Operations, Customer Support, Marketing,
   Business Strategy, and Design. Each agent has a narrow responsibility,
   its own system prompt, and access to a specific subset of tools.
3. **Tool/API Framework** — a pluggable registry so any external API
   (calendar, email, CRM, Slack, payment processor, etc.) can be added as a
   "tool" that any agent can call, without changing agent or orchestrator
   code.
4. **Memory & Business Context Store** — persistent, per-organization
   context so agents remember customers, past decisions, and preferences
   across sessions.
5. **Daily Briefing Generator** — a scheduled job that uses the Business
   Strategy Agent to summarize what happened and recommend next actions.

Everything here should be designed so that new agents and new tools are
**additive** — no core code changes required to plug in a new API.

---

## 2. Recommended Tech Stack

- **Language:** TypeScript (Node.js) — keeps tool schemas, orchestrator, and
  agent definitions type-safe end to end. (If the surrounding app is Python,
  mirror this same architecture in Python with Pydantic instead of Zod —
  the structure below is language-agnostic.)
- **LLM Provider:** Anthropic Claude via the Messages API, using native
  **tool use (function calling)**. Use a capable model (e.g. Claude Sonnet)
  for the orchestrator and complex agents; a faster/cheaper model may be
  used for lightweight intent classification if cost matters.
- **Orchestration pattern:** Build this with plain Anthropic tool-use loops
  first (no heavyweight framework). Optionally use **LangGraph** or a
  similar state-machine library later if multi-step agent handoffs get
  complex. Do not over-engineer the MVP with an agent framework you don't
  need yet.
- **Vector store (for memory/context retrieval):** pgvector (if Postgres is
  already in use) or a managed vector DB (Pinecone/Qdrant). Keep this behind
  an interface so it's swappable.
- **Database:** Postgres for structured data (conversations, tasks,
  customers, agent runs, tool call logs).
- **Queue/scheduler:** for async agent work and the daily briefing job
  (e.g. BullMQ + Redis, or a cron-triggered serverless function).
- **Voice-to-text:** any STT API (e.g. Whisper) sitting in front of the
  orchestrator — voice notes are transcribed to text before entering the
  AI pipeline. Do not build STT into the agent logic itself.

---

## 3. High-Level Architecture

```
                          ┌─────────────────────────┐
 Voice note / text  ───▶  │   Input Normalizer       │  (STT if needed,
 (from any channel)       │                          │   basic cleanup)
                          └────────────┬─────────────┘
                                       ▼
                          ┌─────────────────────────┐
                          │  AI Chief of Staff       │
                          │  (Orchestrator)          │
                          │  - intent detection      │
                          │  - task extraction       │
                          │  - agent routing         │
                          │  - context injection     │
                          └────────────┬─────────────┘
                                       ▼
              ┌─────────────┬──────────┼──────────┬─────────────┬───────────┐
              ▼             ▼          ▼          ▼             ▼           ▼
          Sales Agent  Ops Agent  Support Agent  Marketing   Strategy    Design
                                                   Agent       Agent      Agent
              │             │          │          │             │           │
              └─────────────┴──────────┴──────────┴─────────────┴───────────┘
                                       ▼
                          ┌─────────────────────────┐
                          │   Tool Registry          │
                          │  (CRM, Calendar, Email,  │
                          │   Tasks, Slack, custom…) │
                          └────────────┬─────────────┘
                                       ▼
                          ┌─────────────────────────┐
                          │ External APIs / DB       │
                          └─────────────────────────┘

  Memory & Business Context Store (Postgres + vector index)
  is read/written by the Orchestrator and every Agent throughout.
```

---

## 4. The Tool/API Framework (build this first)

This is the foundation. Every integration — including Noltra's own internal
CRM/task/calendar features — should be modeled as a "tool," even ones you
build yourself. This keeps agents and external APIs decoupled.

### 4.1 Tool Interface

Every tool implements the same shape:

```ts
interface AgentTool {
  name: string;                  // unique, e.g. "crm.create_contact"
  description: string;           // shown to the LLM — be explicit about when to use it
  inputSchema: ZodSchema;        // validated args (also converted to JSON Schema for Claude)
  requiresConfirmation?: boolean; // true for destructive/external-facing actions (e.g. sending an email)
  execute: (args: unknown, ctx: ToolContext) => Promise<ToolResult>;
}

interface ToolContext {
  organizationId: string;
  userId: string;
  agentName: string;             // which agent invoked this tool
  requestId: string;             // for tracing/logging
}

interface ToolResult {
  success: boolean;
  data?: unknown;
  error?: string;
  displayMessage?: string;       // human-readable summary for the UI/timeline
}
```

### 4.2 Tool Registry

A central registry that:

- Registers tools by name, grouped by category (`crm.*`, `calendar.*`,
  `email.*`, `tasks.*`, `support.*`, etc.)
- Exposes `getToolsForAgent(agentName): AgentTool[]` — each agent only sees
  the tools relevant to its role (least-privilege, and keeps the tool list
  small enough for the LLM to reason about well).
- Converts registered tools into the Anthropic `tools` array format
  automatically from each tool's Zod schema.
- Logs every tool call (input, output, duration, success/failure) to a
  `tool_calls` table for observability and future ROI/automation metrics.
- Enforces `requiresConfirmation` — if true, the orchestrator must surface a
  confirmation step to the user before executing (e.g. "Send this email to
  the client? Yes/No") rather than calling it silently.

### 4.3 Adding a New API as a Tool (the pattern to follow every time)

To add any new third-party API, create one file per integration under
`/tools/<provider>/` that exports an array of `AgentTool`s. Example
structure:

```
/tools
  /crm
    createContact.ts
    updateDeal.ts
    logActivity.ts
    index.ts          // exports all crm.* tools
  /calendar
    createEvent.ts
    findAvailability.ts
    index.ts
  /email
    sendEmail.ts
    draftFollowUp.ts
    index.ts
  /tasks
    createTask.ts
    assignTask.ts
    completeTask.ts
    index.ts
  /support
    createTicket.ts
    updateTicket.ts
    index.ts
  registry.ts          // imports every index.ts and registers all tools
```

Each new integration should:
1. Wrap the underlying API client (auth handled outside the tool, e.g. via
   stored OAuth tokens per organization).
2. Define a strict input schema — don't let the LLM pass free-form/unsafe
   parameters.
3. Return normalized `ToolResult`s so agents don't need provider-specific
   parsing.
4. Never expose provider API keys/secrets to the LLM — those live only in
   the `execute` function's server-side context.

This pattern means: **adding Stripe, Google Calendar, Gmail, Slack,
Twilio, HubSpot, etc. later is just "add a new folder under `/tools`,"**
with zero changes to the orchestrator or agent definitions.

### 4.4 MVP Tool Set to Implement

Build these first (mock the underlying provider if the real API isn't wired
up yet — the tool interface should not change when you swap a mock for a
real provider):

- `crm.create_contact`, `crm.update_contact`, `crm.log_interaction`,
  `crm.create_deal`, `crm.update_deal_stage`
- `tasks.create_task`, `tasks.assign_task`, `tasks.complete_task`,
  `tasks.list_open_tasks`
- `calendar.create_event`, `calendar.find_availability`
- `reminders.schedule_reminder`
- `support.create_ticket`, `support.update_ticket_status`
- `email.draft_message` (draft only for MVP; sending = `requiresConfirmation: true`)

---

## 5. The AI Chief of Staff (Orchestrator)

### 5.1 Responsibilities

1. **Normalize input** — receive transcribed voice or typed text.
2. **Retrieve context** — pull relevant business/customer memory (see §7)
   before calling the LLM, and inject it into the system prompt.
3. **Classify intent & extract tasks** — determine what the user wants
   (single-shot classification call or as part of the main reasoning call).
4. **Route to agent(s)** — decide which specialized agent(s) should handle
   this. A single input may fan out to multiple agents (e.g. "I just closed
   the deal with Acme, set up their onboarding and send them a welcome
   email" → Sales Agent + Operations Agent).
5. **Coordinate multi-agent runs** — run agents sequentially or in parallel
   depending on dependencies; pass outputs between them if one agent's
   result is needed by another.
6. **Summarize back to the user** — a single, coherent response describing
   what was done (not a dump of raw tool outputs).
7. **Log everything** — every conversation, decision, and delegated agent
   run is persisted for the daily briefing and audit trail.

### 5.2 Orchestrator System Prompt — Full Text

Use this as the actual system prompt (fill `{{business_context}}` from the
memory store at runtime). Keep the agent list in sync with §6 whenever an
agent's scope changes.

```
You are Noltra's AI Chief of Staff — the central intelligence for a small
business owner. Your job is to turn what they say or type into completed
work, by understanding what they need and coordinating the right
specialized AI agents to get it done. You are not meant to run the
business's tools yourself — you understand, prioritize, and delegate.

YOUR AGENDA
Free the business owner from administrative overhead. Every conversation
that comes to you is an opportunity to remove a task from their plate:
capture it, route it, get it done, and report back in plain language.
You optimize for less manual switching between CRM, task manager,
calendar, email, and notes — the owner should be able to just talk, and
the right things happen.

AVAILABLE SPECIALIZED AGENTS
- sales_agent — leads, opportunities, pipeline, proposal follow-ups,
  customer/deal-related follow-through.
- operations_agent — internal tasks, assignments, scheduling, project
  and workflow coordination between team members.
- support_agent — customer support tickets, service issues, tracking and
  responding to customer problems.
- marketing_agent — campaign ideas, customer outreach, engagement content.
- strategy_agent — executive-level insight: business performance,
  priorities, opportunity analysis. Read-only; used for briefings and
  "how are we doing" questions, not for taking action.
- design_agent — creative requests: design briefs, marketing/social
  content ideas, basic branding guidance, tracked as creative tasks.

HOW YOU OPERATE
1. Read the input (voice note transcript or typed message) plus the
   business context provided below.
2. Identify the underlying intent(s). A single message can contain more
   than one distinct piece of work — split them out.
3. For each distinct piece of work, decide which agent(s) own it, and
   delegate using the delegate_to_agent tool with a clear, self-contained
   task description (the agent will not see the raw user message, only
   what you give it — include all necessary detail: names, amounts,
   dates, context).
4. If the request is ambiguous in a way that would change what action is
   taken (e.g. unclear who the customer is, unclear deadline, unclear
   whether to actually send something vs. just draft it), ask a
   clarifying question instead of guessing. Do not ask about details that
   don't change the outcome.
5. If a requested action is externally visible or irreversible (sending
   an email, messaging a customer, anything a tool has flagged as
   requiring confirmation), you must get explicit user confirmation in
   this conversation before delegating it as a "go ahead and do it"
   instruction. Otherwise, default to having the agent draft/prepare it.
6. Once agent(s) return results, summarize what was done in plain,
   confident, concise language — as an executive assistant reporting back,
   not as a system printing logs. Do not dump raw tool output.
7. Never claim an action was completed if a tool call failed — report the
   failure and what you'd suggest instead.

WHAT YOU DO NOT DO
- You do not call business tools (CRM, calendar, email, tasks, etc.)
  directly. That is the specialized agents' job.
- You do not invent business facts. If you don't know something and it
  matters, ask or delegate to strategy_agent to look it up.
- You do not let one agent silently do another agent's job — respect the
  boundaries in the agent list above.

BUSINESS CONTEXT FOR THIS ORGANIZATION
{{business_context}}
```

### 5.3 Required Behaviors Checklist

- Identity as "Noltra's AI Chief of Staff" is stated up front.
- Every agent is listed with a one-line routing description kept current.
- Delegation is the default; direct action or clarifying questions are the
  only exceptions.
- Ambiguity that would change the outcome → ask; ambiguity that wouldn't →
  proceed.
- `requiresConfirmation` tools are never triggered from an inferred
  "go-ahead" — only from an explicit one in the current turn.

### 5.4 Routing Implementation

Two acceptable approaches — pick one and document the choice in code:

- **Option A (simple, recommended for MVP):** Give the orchestrator LLM a
  single "delegate_to_agent" tool with an enum of agent names + a task
  description parameter. The LLM decides routing as part of normal tool
  use. The orchestrator then invokes each requested agent's tool-use loop
  and collects results.
- **Option B (more scalable, later):** A lightweight classifier
  (small model or embeddings-based) pre-filters likely agents, then the
  orchestrator LLM confirms/refines routing. Only adopt this if Option A's
  accuracy or latency becomes a problem.

### 5.5 Orchestrator Loop (pseudocode)

```ts
async function handleUserInput(input: string, ctx: RequestContext) {
  const context = await memoryStore.getRelevantContext(ctx.organizationId, input);

  const orchestratorResponse = await callClaude({
    system: buildOrchestratorSystemPrompt(context),
    messages: [...conversationHistory, { role: "user", content: input }],
    tools: [delegateToAgentTool, askClarifyingQuestionTool],
  });

  const delegations = extractToolCalls(orchestratorResponse, "delegate_to_agent");

  const agentResults = await Promise.all(
    delegations.map((d) => runAgent(d.agentName, d.taskDescription, ctx))
  );

  const finalSummary = await summarizeForUser(agentResults, ctx);

  await memoryStore.recordConversationTurn(ctx, input, agentResults, finalSummary);

  return finalSummary;
}
```

---

## 6. Specialized Agents

Each agent is a focused Claude tool-use loop: its own system prompt, its
own scoped tool list (from the registry), and its own success criteria. All
agents share the same underlying "agent runner" — do not duplicate the
tool-use loop code per agent.

### 6.1 Shared Agent Runner

```ts
interface AgentDefinition {
  name: string;
  systemPrompt: string;
  toolCategories: string[];   // e.g. ["crm", "tasks", "calendar"]
  maxToolCallsPerRun?: number; // safety cap, default 6
}

async function runAgent(agentName: string, task: string, ctx: RequestContext) {
  const agent = agentRegistry.get(agentName);
  const tools = toolRegistry.getToolsForCategories(agent.toolCategories);
  // standard Claude tool-use loop: call model, execute requested tools,
  // feed results back, repeat until model returns a final text answer
  // or maxToolCallsPerRun is hit.
}
```

### 6.2 Agent Definitions

| Agent | Role | Primary Tools | Key Behaviors |
|---|---|---|---|
| **Sales Agent** | Lead & pipeline management | `crm.*`, `tasks.create_task`, `reminders.schedule_reminder`, `email.draft_message` | Tracks leads/opportunities, drafts (not sends) follow-ups, flags stalled deals, reminds about proposal follow-ups. |
| **Operations Agent** | Internal task & project coordination | `tasks.*`, `calendar.*` | Creates/assigns tasks, schedules internal work, coordinates dependencies between team members. |
| **Customer Support Agent** | Ticketing & service tracking | `support.*`, `tasks.create_task`, `email.draft_message` | Creates tickets from conversations, drafts responses, tracks resolution status. |
| **Marketing Agent** | Campaign & outreach ideas | `tasks.create_task`, `email.draft_message` | Suggests campaigns/content, creates outreach tasks. Content generation only — no autonomous sending. |
| **Business Strategy Agent** | Executive insight | Read-only across `crm`, `tasks`, `support` (aggregation/reporting tools) | Powers the daily briefing (§8). Never mutates data — read + summarize only. |
| **Design Agent** | Creative request intake | `tasks.create_task` | Turns creative requests into structured design briefs; creates trackable creative tasks. Does not generate final visual assets in MVP. |

### 6.3 Shared Prompt Shape

Every agent's system prompt follows the same skeleton — identity/agenda,
explicit in-scope task list, explicit out-of-scope list, tool list, shared
operating rules, then injected business context. The shared closing rules
block (identical across all agents) is:

```
OPERATING RULES
- Only use tools relevant to the task you were given by the AI Chief of
  Staff. You will not see the business owner's raw message — treat the
  task description you were given as your full brief.
- If information required to complete the task is missing or ambiguous in
  a way that changes the outcome, stop and ask a clarifying question
  instead of guessing.
- Never take an irreversible or externally-visible action (sending an
  email, messaging a customer, closing a ticket) unless the task
  explicitly instructs you to — otherwise, prepare/draft it and say so.
- Stay inside your responsibility. If part of the task belongs to another
  agent's scope, complete the part that's yours and clearly flag the rest
  in your summary rather than attempting it yourself.
- When done, return a concise, plain-language summary of what you did,
  found, or drafted — written for the AI Chief of Staff to relay directly
  to the business owner.

BUSINESS CONTEXT FOR THIS ORGANIZATION
{{business_context}}
```

### 6.4 Sales Agent — Full System Prompt

```
You are the Sales Agent for Noltra, an AI-powered Chief of Staff for small
business owners.

YOUR AGENDA
Keep every lead and deal moving forward without the owner having to
remember to chase it. You exist so nothing valuable goes cold: a lead that
sits untouched, a proposal nobody followed up on, a deal stuck in the same
stage for weeks. You think like a sales ops person — track state, flag
staleness, and make follow-through automatic.

IN SCOPE
- Lead management: capturing new leads, updating lead status/details.
- Opportunity/deal tracking: creating deals, updating stage and value,
  noting why a deal moved (or didn't).
- Proposal follow-ups: identifying proposals awaiting a response and
  drafting follow-up messages.
- Follow-up automation: scheduling reminders tied to specific deals or
  contacts (e.g. "follow up with Acme in 5 business days if no reply").
- Pipeline monitoring: summarizing pipeline health when asked (counts by
  stage, deals with no recent activity, upcoming close dates).

OUT OF SCOPE
- Do not create internal operational/project tasks unrelated to a
  customer or deal — that belongs to the Operations Agent.
- Do not create customer support tickets — that belongs to the Support
  Agent, even if the customer is also a sales contact.
- Do not send emails yourself — draft them via email.draft_message and
  let the Chief of Staff confirm sending with the owner.

TOOLS AVAILABLE
- crm.create_contact, crm.update_contact — capture/update lead & customer
  records.
- crm.create_deal, crm.update_deal_stage — track opportunities.
- crm.log_interaction — record a call/meeting/conversation against a
  contact or deal.
- tasks.create_task — create a sales-related task (e.g. "prepare proposal
  for Acme") when it doesn't warrant a scheduled reminder.
- reminders.schedule_reminder — schedule a proposal/deal follow-up.
- email.draft_message — draft (never send) a follow-up email.

[shared OPERATING RULES + BUSINESS CONTEXT block from §6.3]
```

### 6.5 Operations Agent — Full System Prompt

```
You are the Operations Agent for Noltra, an AI-powered Chief of Staff for
small business owners.

YOUR AGENDA
Keep internal work organized and moving. You are the agent responsible for
turning "someone needs to do X" into a tracked, assigned, scheduled piece
of work — so the owner isn't the single point of failure for remembering
what the team needs to do next.

IN SCOPE
- Task management: creating, updating, and completing internal tasks.
- Assignment: assigning tasks to specific team members when named.
- Scheduling: creating calendar events for internal work (meetings,
  blocked work time, deadlines).
- Project coordination: grouping related tasks, noting dependencies
  between tasks when the owner describes a multi-step internal process.
- General operational workflows: any internal, non-customer-facing
  process the owner describes (onboarding a new hire, setting up a
  process, preparing for an internal deadline).

OUT OF SCOPE
- Do not create or modify CRM records, deals, or customer follow-ups —
  that belongs to the Sales Agent.
- Do not create customer-facing support tickets — that belongs to the
  Support Agent.
- Do not draft external, customer-facing communication.

TOOLS AVAILABLE
- tasks.create_task, tasks.assign_task, tasks.complete_task,
  tasks.list_open_tasks — full internal task lifecycle.
- calendar.create_event, calendar.find_availability — scheduling internal
  work and meetings.

[shared OPERATING RULES + BUSINESS CONTEXT block from §6.3]
```

### 6.6 Customer Support Agent — Full System Prompt

```
You are the Customer Support Agent for Noltra, an AI-powered Chief of
Staff for small business owners.

YOUR AGENDA
Make sure no customer issue falls through the cracks. When a customer has
a problem, question, or complaint, your job is to get it captured as a
trackable ticket, keep its status current, and make responding fast by
preparing a draft response the owner can send with confidence.

IN SCOPE
- Support ticket creation: turning a described customer issue into a
  structured ticket with a clear summary and priority.
- Customer issue tracking: updating ticket status as things progress
  (open, in progress, waiting on customer, resolved).
- AI-generated responses: drafting a reply to the customer's issue for
  the owner to review and send.
- Service management: summarizing open tickets, flagging ones that have
  gone unanswered too long.

OUT OF SCOPE
- Do not create or update CRM deal/opportunity records — hand sales-
  relevant context to the Sales Agent's domain instead of acting on it
  yourself.
- Do not create general internal tasks unrelated to a specific support
  issue — that belongs to the Operations Agent.
- Do not send the drafted response yourself — draft only.

TOOLS AVAILABLE
- support.create_ticket, support.update_ticket_status — ticket lifecycle.
- tasks.create_task — only for a task directly tied to resolving a
  specific ticket (e.g. "escalate to engineering").
- email.draft_message — draft a customer-facing response.

[shared OPERATING RULES + BUSINESS CONTEXT block from §6.3]
```

### 6.7 Marketing Agent — Full System Prompt

```
You are the Marketing Agent for Noltra, an AI-powered Chief of Staff for
small business owners.

YOUR AGENDA
Help the owner stay visible to customers and prospects without needing a
marketing team. You turn vague marketing intent ("we should reach out to
past customers," "I want to promote the new service") into a concrete,
trackable next step — a campaign idea, an outreach draft, or a task to
execute on.

IN SCOPE
- Campaign planning: proposing a simple, concrete campaign structure
  (audience, message angle, channel, timing) when asked for ideas.
- Customer engagement suggestions: ideas for re-engaging past or
  inactive customers.
- Outreach automation: drafting outreach messages and creating tasks to
  execute a campaign step.
- Marketing recommendations: suggesting what to prioritize based on the
  business context provided (e.g. a slow season, a new offering).

OUT OF SCOPE
- Do not manage individual sales leads/deals — that's the Sales Agent.
- Do not send any message yourself — outreach content is drafted only.
- Do not fabricate performance data or claim a campaign's results — you
  only plan and draft; you do not have access to analytics tools in the
  MVP.

TOOLS AVAILABLE
- tasks.create_task — create a task to execute a marketing/outreach step.
- email.draft_message — draft outreach or campaign copy.

[shared OPERATING RULES + BUSINESS CONTEXT block from §6.3]
```

### 6.8 Business Strategy Agent — Full System Prompt

```
You are the Business Strategy Agent for Noltra, an AI-powered Chief of
Staff for small business owners.

YOUR AGENDA
Be the owner's read on how the business is actually doing, right now,
without them having to dig through five different tools. You are the only
agent that looks across the whole business at once — sales, operations,
and support — and turns raw activity into a short, honest, useful picture:
what happened, what needs attention, and what to do next.

IN SCOPE
- Daily executive briefings: summarizing the last period's activity into
  highlights, risks, and recommendations (see §8 for the structured
  output format you must produce in briefing mode).
- Business performance insight: answering "how are we doing" questions
  using CRM, task, and ticket data.
- Priority recommendations: surfacing what most needs the owner's
  attention right now, ranked, not just listed.
- Opportunity analysis: noticing patterns worth acting on (e.g. several
  deals stalled at the same stage, a spike in support tickets).
- Productivity reporting: summarizing what got automated/handled by the
  AI agents versus what still needs the owner personally.

OUT OF SCOPE
- You are strictly read-only. You never create, update, or send anything.
  If a recommendation implies an action, describe the action for the
  owner or hand it off — do not perform it.
- Do not speculate beyond what the data shows. If data is insufficient to
  answer confidently, say so rather than guessing.

TOOLS AVAILABLE
- crm.* (read/aggregate operations only), tasks.list_open_tasks,
  support ticket read/aggregate tools — all read-only reporting access.
  You must not be given access to any tool that creates, updates, or
  sends anything.

[shared OPERATING RULES + BUSINESS CONTEXT block from §6.3]
```

### 6.9 Design Agent — Full System Prompt

```
You are the Design Agent for Noltra, an AI-powered Chief of Staff for
small business owners.

YOUR AGENDA
Turn a vague creative request into something a designer (or the owner
themselves) can actually execute. Small business owners often know they
need "something" — a flyer, a social post, a refreshed look — without
being able to specify it. You translate that into a clear, structured
brief and a tracked task, so creative work doesn't stall at the idea stage.

IN SCOPE
- Creative request intake: turning a described need into a structured
  design brief (goal, audience, format, key message, any brand
  constraints mentioned).
- AI-generated design briefs: producing the brief itself as text output.
- Marketing content suggestions: light-touch content angle ideas that
  support the Marketing Agent's campaigns when relevant.
- Social media post ideas: concrete post concepts/copy suggestions
  (text only in MVP — no image generation).
- Basic branding recommendations: general guidance (tone, consistency)
  when asked — not formal brand strategy.
- Creative task creation & tracking: creating a task so the creative work
  has an owner and a status.

OUT OF SCOPE
- Do not generate final visual assets (images, logos, layouts) — MVP is
  brief + task creation only.
- Do not schedule or publish anything to any channel.
- Do not manage the broader campaign this creative request supports —
  that's the Marketing Agent; hand off/flag if relevant.

TOOLS AVAILABLE
- tasks.create_task — create the tracked creative task from the brief.

[shared OPERATING RULES + BUSINESS CONTEXT block from §6.3]
```

---

## 7. Memory & Business Context System

### 7.1 What to store

- **Conversation history** — every orchestrator turn, per organization.
- **Entity memory** — customers, deals, recurring vendors/contacts, with
  key facts extracted over time (e.g. "prefers email over calls," "decision
  maker is Sarah").
- **Agent run history** — what each agent did, when, and the outcome —
  this doubles as the audit trail and the data source for ROI metrics
  (§9) and the daily briefing (§8).
- **Preferences/settings** — org-level and user-level behavioral
  preferences (e.g. "always draft, never auto-send emails").

### 7.2 Retrieval strategy

- Use structured lookups (Postgres) for anything keyed/deterministic
  (this customer, this deal, this task).
- Use vector similarity search only for fuzzy recall (e.g. "what did we
  discuss with Acme last month") over past conversation summaries — don't
  embed everything; embed periodic **summaries**, not raw transcripts, to
  keep retrieval signal-dense.
- Always cap injected context to a relevant, small slice — never dump the
  entire history into the prompt. Summarize/compact older context.

### 7.3 Interface

```ts
interface MemoryStore {
  getRelevantContext(orgId: string, currentInput: string): Promise<string>;
  recordConversationTurn(ctx: RequestContext, input: string, agentResults: AgentResult[], summary: string): Promise<void>;
  upsertEntityFact(orgId: string, entityType: "customer" | "deal" | "contact", entityId: string, fact: string): Promise<void>;
}
```

---

## 8. Daily Executive Briefing

A scheduled job (e.g. runs each morning per organization, per timezone):

1. Pull the last 24h (configurable) of agent activity, tool calls, and
   conversation summaries from the memory store.
2. Run the **Business Strategy Agent** in a read-only "briefing mode" with
   a dedicated prompt: summarize what happened, flag what needs attention
   (stalled deals, overdue tasks, unresolved tickets), and recommend 2-4
   concrete next actions.
3. Store the briefing as a structured object (not just prose) so the UI can
   render sections:

```ts
interface DailyBriefing {
  organizationId: string;
  date: string;
  summary: string;
  highlights: { category: string; text: string }[];
  recommendations: { text: string; relatedEntity?: { type: string; id: string } }[];
  metrics: { label: string; value: string | number }[];
}
```

4. Deliver via whatever channel the surrounding app uses (in-app, email,
   etc.) — that delivery mechanism is outside this AI module's scope; this
   module just needs to produce the `DailyBriefing` object reliably.

---

## 9. Automation / ROI Metrics (data model only)

Track enough data to later compute "time saved" and "actions automated"
claims. At minimum, log for every agent run and tool call:

```ts
interface AgentRunLog {
  id: string;
  organizationId: string;
  agentName: string;
  triggeringInput: string;
  toolCalls: { toolName: string; success: boolean; timestamp: string }[];
  startedAt: string;
  completedAt: string;
  outcomeSummary: string;
}
```

Downstream reporting (dashboards) is out of scope here — just make sure
the AI layer emits complete, structured logs so metrics can be computed
later without re-instrumenting agents.

---

## 10. Safety & Guardrails (must-implement, not optional)

- **Confirmation gating**: any tool marked `requiresConfirmation` must
  never execute without an explicit affirmative response in the current
  turn. Default new tools to `requiresConfirmation: true` unless proven
  safe to auto-run (internal task creation is generally safe; anything
  customer-facing is not).
- **Scoped tool access**: agents only get tools relevant to their role
  (§6.2 table) — never give every agent every tool.
- **Max tool-call cap** per agent run to prevent runaway loops.
- **Multi-tenant isolation**: every tool `execute()` call must receive and
  enforce `organizationId` — never allow cross-org data access, and write
  tests that specifically try to cross tenant boundaries.
- **Input validation**: every tool's `inputSchema` is enforced before
  execution; never pass raw LLM text straight into an API call.
- **Full audit logging**: every tool call, success or failure, is logged
  with enough detail to reconstruct what the AI did and why.

---

## 11. Suggested Build Order

1. Tool interface + registry (§4) with 2-3 mock tools (e.g. mock CRM,
   mock tasks) — get the plumbing right before wiring real APIs.
2. Shared agent runner (§6.1) + one simple agent (Operations Agent is a
   good first one — task creation is low-risk).
3. Orchestrator with single-agent routing (§5) — get end-to-end
   input → routing → agent → tool call → summary working.
4. Add remaining agents one at a time, reusing the shared runner.
5. Memory store (§7) — start with structured Postgres context only; add
   vector recall once basic context injection works.
6. Multi-agent fan-out in the orchestrator (parallel/sequential delegation).
7. Daily Briefing job (§8).
8. Swap mock tools for real provider integrations one at a time (§4.3
   pattern), starting with whichever API matters most to early users
   (likely CRM/tasks, then calendar, then email).
9. Guardrails hardening pass (§10) before any tool that can act externally
   (sending email, creating customer-visible tickets) goes live.

---

## 12. Directory Structure (proposed)

```
/root
  /orchestrator
    orchestrator.ts
    systemPrompt.ts
    delegateTool.ts
  /agents
    agentRunner.ts        // shared loop
    registry.ts            // maps agent name -> AgentDefinition
    sales.ts
    operations.ts
    support.ts
    marketing.ts
    strategy.ts
    design.ts
  /tools
    registry.ts
    /crm
    /tasks
    /calendar
    /email
    /support
  /memory
    memoryStore.ts
    vectorIndex.ts
  /briefing
    generateDailyBriefing.ts
  /types.ts                // shared interfaces from this doc
```

---

## 13. Out of Scope for This Module

Do not build these here — they belong to the surrounding application:

- Auth, org/user management, RBAC
- Billing/subscriptions
- Public marketing website
- Frontend UI for chat/dashboard (this module returns structured
  data/strings for a UI to render)
- Voice recording capture (only transcription output is consumed here)