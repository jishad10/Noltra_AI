# Noltra AI Agent API Reference

Base URL (local dev): `http://localhost:8000`
Interactive docs (auto-generated from this same code): `http://localhost:8000/docs`

All request/response bodies are JSON. Most endpoints carry no auth layer
by design - the doc scopes auth/org management to the surrounding app
(see `NOLTRA_AI_AGENT_INSTRUCTIONS.md` §13).

`POST /api/v1/chat` and `POST /api/v1/agents/{agent_name}/run` are the
exception: both **require**

```http
Authorization: Bearer <access_token>
```

The token must be HS256-signed with `JWT_ACCESS_SECRET` and unexpired
(`401` otherwise). Its claims are the *only* source of identity for the
request - there is no `organization_id`/`user_id` in the body:

| Claim | Used as |
|---|---|
| `sub` | `user_id` |
| `organizationId` | `organization_id` |

The same token is also threaded through to any tool the agent(s) end up
calling in that turn - currently only `meta.*` tools consume it (they call
the Meta integration on `mordechaib-backend` using the caller's own token,
and fail with a clear tool error if it's somehow missing by the time a
tool runs).

## Endpoint index

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Service health check |
| POST | `/api/v1/chat` | Talk to the AI Chief of Staff (main entry point; streamed as Server-Sent Events) |
| POST | `/api/v1/recordings/analyze` | Analyze a call/Zoom/meeting transcript (analysis only - see below) |
| POST | `/api/v1/ai/jobs/analyze-source` | Service-authenticated, stateless analysis of inline call/meeting context; returns `requestId`/`actions`/`analysis` JSON only |
| POST | `/api/v1/ai/actions/refine` | Resolve one clarification answer into an action's payload, preserving its `actionId`/`actionType` |
| POST | `/api/v1/ai/actions/execution-results` | Optional, not yet called by Main Backend; acknowledges execution-result feedback |
| POST | `/api/v1/ai/agents/{agentId}/heartbeat` | Forward an AI agent heartbeat to the backend internal gateway (optional observability, not consumed by Main Backend) |
| POST | `/api/v1/ai/jobs/{jobId}/events` | Forward validated AI job progress to the backend internal gateway (optional observability, not consumed by Main Backend) |
| GET | `/api/v1/agents` | List specialized agents |
| POST | `/api/v1/agents/{agent_name}/run` | Run one agent directly (bypasses the orchestrator) |
| GET | `/api/v1/tools` | List every registered tool |
| GET | `/api/v1/tools/agent/{agent_name}` | List tools scoped to one agent |
| GET | `/api/v1/memory/{organization_id}/context` | Get relevant business context for a query |
| GET | `/api/v1/memory/{organization_id}/conversations` | List recent conversation turns |
| GET | `/api/v1/memory/{organization_id}/facts` | List stored entity facts |
| POST | `/api/v1/memory/{organization_id}/facts` | Upsert an entity fact |
| GET | `/api/v1/memory/{organization_id}/tool-calls` | Audit log of tool calls |
| GET | `/api/v1/briefing/{organization_id}` | Generate the daily executive briefing |

## AI gateway job workflow

Every `/api/v1/ai/*` route requires:

```http
x-ai-actions-secret: <AI_ACTIONS_SHARED_SECRET>
```

They are for trusted backend-to-AI traffic, not browser clients. `analyze-source`
and `actions/refine` are both pure, stateless JSON-in/JSON-out calls: the backend
sends all the context they need inline in the request body, and neither route ever
calls back into the backend to fetch data or to submit a proposal, task, meeting, or
job event - see `AI_SERVICE_ROUTES_API.md` for the full request/response shape of
both. Only `CREATE_TASK` and `SCHEDULE_MEETING` actions are ever returned.

```json
// analyze-source (abridged - see AI_SERVICE_ROUTES_API.md for the full context shape)
{
  "schemaVersion": "1.0",
  "jobId": "source-zoom_meeting-meeting-123",
  "organizationId": "org-123",
  "source": {"type": "ZOOM_MEETING", "id": "meeting-123"},
  "context": {
    "organization": {"timezone": "Asia/Dhaka"},
    "effectiveTimezone": "Asia/Dhaka",
    "transcript": {"text": "..."}
  }
}
```

There is no `agent` field - Main Backend doesn't choose or assign one. Each
returned action's `proposedByAgent` is a real Main Backend agent ObjectId (e.g.
`"66cc9bdfa847ea856c7b41a1"`, never a semantic id like `"operations-agent"`),
selected by this service from its synchronized agent catalog - see the "Agent
catalog synchronization" section of `AI_SERVICE_ROUTES_API.md`.

The backend owns all raw data, signed media URLs, approval records, and external
execution - approving a proposal is the only thing that creates a Task or Meeting.
`/api/v1/ai/agents/{agentId}/heartbeat` and `/api/v1/ai/jobs/{jobId}/events` remain
available for optional observability but are not currently consumed by Main Backend.

---

## GET `/health`

Service health check, including whether the LLM provider is configured.

**Response `200`**

| Field | Type | Description |
|---|---|---|
| `status` | `"ok"` | Always `"ok"` if the process is up |
| `llm_provider` | string | Currently `"openai"` |
| `llm_model` | string | Model name in use (`OPENAI_MODEL`, default `gpt-4o`) |
| `llm_configured` | boolean | Whether `OPENAI_API_KEY` is set |

```json
{
  "status": "ok",
  "llm_provider": "openai",
  "llm_model": "gpt-4o",
  "llm_configured": true
}
```

---

## POST `/api/v1/chat`

The single entry point for the AI agent layer (build instructions §5).
Send it typed text or a transcribed voice note; the orchestrator
classifies intent, delegates to one or more specialized agents, and
returns one plain-language summary - never raw tool output.

The response is streamed as
[Server-Sent Events](https://html.spec.whatwg.org/multipage/server-sent-events.html)
(`Content-Type: text/event-stream`) so the client can show what the AI is
doing while it works, and the summary as it is written. The last event,
`result`, carries the final response (see **Final result** below) - the
same fields this route has always returned.

Requires `Authorization: Bearer <access_token>` - see **Auth** above.
`organization_id`/`user_id` come from the token, not the body.

### Request body

| Field | Type | Required | Description |
|---|---|---|---|
| `message` | string | yes | Typed message or transcribed voice note text |
| `agent` | string \| null | no | Conversation target. Omit it, or use `orchestrator`/`Laura`, for the Chief of Staff to choose among all six agents. Use a stable id such as `sales_agent` or persona name such as `Stitch` to select one specialist. |
| `allowed_agents` | string[] \| null | no | Advanced restriction to stable ids or persona names. `null`/omitted = every agent allowed. An unknown name is a `400`; delegating outside the list is refused rather than executed. |

```json
{
  "message": "I just closed the deal with Acme Corp for $12,000, set up their onboarding, and send them a welcome email",
  "agent": "orchestrator"
}
```

To talk only with Sales, use `"agent": "Stitch"` (or
`"agent": "sales_agent"`). The six personas are Stitch (Sales), Classy
(Customer Support), Busy (Operations), Dexter (Strategy), Happy (Design), and
Sosi (Marketing).

### Attaching files

Send `multipart/form-data` instead of JSON to attach files. The stream and
the final result are exactly the same.

| Form field | Required | Description |
|---|---|---|
| `files` | no | The files. Repeat the field for several (any field name works, e.g. `file` or `files[]`). Up to 5 files and 20 MB per request |
| `message` | no, when files are attached | The message. Without one, the AI is asked to review the files |
| `agent` | no | Same as the JSON field |
| `allowed_agents` | no | Same as the JSON field. Repeat the field for each agent |

Supported types: **PDF, DOCX, PNG, JPEG, WEBP, GIF**. The type is detected
from the file's contents, not its name, and legacy `.doc` is not supported.

- **Images** and **PDFs with no text layer** (scans) are sent to the model
  to read directly, so `OPENAI_MODEL` must support images and PDF input.
- **PDFs with text** and **DOCX** files have their text extracted (DOCX
  paragraphs and tables, not headers, footers, or embedded images). Each
  file's text is limited to the first 50,000 characters, and the model is
  told when a file was cut short.
- The AI and every agent it delegates to see the files, and they are sent
  on each of their model calls, so large files make a turn slower and more
  expensive.
- Files are used for this turn only: they are not written to memory or logs,
  and the AI cannot refer back to them in a later message.

The limits are set by `CHAT_MAX_UPLOAD_BYTES`, `CHAT_MAX_ATTACHMENTS`, and
`CHAT_MAX_ATTACHMENT_TEXT_CHARS`. If you raise the size limit, raise
`client_max_body_size` in nginx too.

```bash
curl -N -X POST http://localhost:8001/api/v1/chat \
  -H "Authorization: Bearer $TOKEN" \
  -F "message=What is the invoice total?" \
  -F "files=@invoice.pdf"
```

```js
const body = new FormData();
body.append("message", message);
for (const file of fileInput.files) body.append("files", file);

// Don't set Content-Type yourself: the browser adds it with the multipart boundary.
const res = await fetch("/api/v1/chat", {
  method: "POST",
  headers: { Authorization: `Bearer ${token}` },
  body,
});
// Read the stream exactly as shown under "Consuming it".
```

### Events

| `event` | `data` | When |
|---|---|---|
| `activity` | `{stage, agent, agent_display_name, message, ...}` | Each progress step (see stages below) |
| `text_delta` | `{text}` | The next fragment of the summary. Append it to what's shown so far |
| `text_reset` | `{}` | Clear the streamed text - it was preamble before a tool call, not the answer |
| `result` | `ChatResponse` (see **Final result** below) | Last event on success. Its `summary` is authoritative - replace the streamed text with it |
| `error` | `{status, detail}` | Last event on failure: `503` model/config unavailable, `500` unexpected |

The server also sends `: ping` comment lines every few seconds while it
is quiet. `EventSource`-style parsers ignore them.

**`activity` stages**

| `stage` | `agent` | Extra fields | Example `message` |
|---|---|---|---|
| `planning` | `orchestrator` | | `Reading your request and deciding who should handle it` |
| `delegating` | specialist id | `task` - the brief Laura gave the agent | `Handing this to Stitch` |
| `tool_started` | specialist id | `tool` | `Stitch: Reviewing the deal pipeline` |
| `tool_finished` | specialist id | `tool`, `success`, `duration_ms` | `Stitch: Reviewing the deal pipeline - done` |
| `agent_finished` | specialist id | | `Stitch finished` |
| `reviewing` | `orchestrator` | | `Reviewing the results` |

`agent_display_name` is the persona (`Laura` for the orchestrator,
`Stitch`, `Busy`, ...). Several agents can run at the same time, so
group `activity` events by `agent` rather than assuming one at a time.
Events never include tool arguments or tool output.

### Example stream

```text
event: activity
data: {"stage": "planning", "agent": "orchestrator", "agent_display_name": "Laura", "message": "Reading your request and deciding who should handle it"}

event: activity
data: {"stage": "delegating", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Handing this to Busy", "task": "List the open onboarding tasks"}

event: activity
data: {"stage": "tool_started", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Busy: Reviewing open tasks", "tool": "tasks.list_open_tasks"}

event: activity
data: {"stage": "tool_finished", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Busy: Reviewing open tasks - done", "tool": "tasks.list_open_tasks", "success": true, "duration_ms": 41.2}

event: activity
data: {"stage": "agent_finished", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Busy finished"}

event: activity
data: {"stage": "reviewing", "agent": "orchestrator", "agent_display_name": "Laura", "message": "Reviewing the results"}

event: text_delta
data: {"text": "Two onboarding"}

event: text_delta
data: {"text": " tasks are still open."}

event: result
data: {"request_id": "uuid", "summary": "Two onboarding tasks are still open.", "agent_results": [...], "pending_confirmations": [], "clarifying_question": null}
```

### Consuming it

Browser `EventSource` only supports `GET`, so read the `POST` response
body as a stream (or use a library such as `@microsoft/fetch-event-source`):

```js
const res = await fetch("/api/v1/chat", {
  method: "POST",
  headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
  body: JSON.stringify({ message }),
});
if (!res.ok) throw await res.json(); // 400/401/422 arrive as normal JSON, before any stream

const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
let buffer = "";
for (;;) {
  const { value, done } = await reader.read();
  if (done) break;
  buffer += value;
  let end;
  while ((end = buffer.indexOf("\n\n")) !== -1) {
    const block = buffer.slice(0, end);
    buffer = buffer.slice(end + 2);
    const event = /^event: (.*)$/m.exec(block)?.[1] ?? "message";
    const data = /^data: (.*)$/m.exec(block)?.[1];
    if (data === undefined) continue; // ": ping" keep-alive
    const payload = JSON.parse(data);
    if (event === "activity") showActivity(payload);
    else if (event === "text_delta") appendSummary(payload.text);
    else if (event === "text_reset") clearSummary();
    else if (event === "result") showFinalResponse(payload); // ChatResponse
    else if (event === "error") showError(payload);
  }
}
```

If the client disconnects, the turn is cancelled server-side.

### Final result (`result` event data)

| Field | Type | Description |
|---|---|---|
| `request_id` | string | Id for this turn (also stamped on every tool call log) |
| `summary` | string | The Chief of Staff's plain-language report back to the user |
| `agent_results` | `AgentResult[]` | One entry per agent that was delegated to (empty if the orchestrator only asked a clarifying question) |
| `pending_confirmations` | `PendingConfirmation[]` | Always `[]` today - no registered tool requires confirmation, so every tool call an agent decides to make executes immediately. Reserved for a future tool marked `requiresConfirmation` |
| `clarifying_question` | string \| null | Set (and `agent_results` empty) if the orchestrator needs more info before acting |

**`AgentResult`**

| Field | Type | Description |
|---|---|---|
| `agent_name` | string | Which specialized agent ran (see [Agents](#get-apiv1agents)) |
| `summary` | string | That agent's own plain-language summary of what it did |
| `tool_calls` | `ToolCallLog[]` | Every tool call this agent made (see below) |
| `data` | any[] | Raw result payload returned by each tool call, in order |
| `pending_confirmations` | `PendingConfirmation[]` | This agent's own pending confirmations (always `[]` today - see note above) |

**`ToolCallLog`**

| Field | Type | Description |
|---|---|---|
| `tool_name` | string | e.g. `"tasks.create_task"` |
| `organization_id` | string | |
| `agent_name` | string | Which agent invoked it |
| `request_id` | string | |
| `input` | object | Arguments the LLM passed (pre-validation) |
| `success` | boolean | |
| `duration_ms` | number | |
| `timestamp` | string (ISO 8601) | |

**`PendingConfirmation`**

| Field | Type | Description |
|---|---|---|
| `tool_name` | string | e.g. `"email.send_message"` |
| `agent_name` | string | Which agent wanted to call it |
| `args` | object | The arguments it wanted to call it with |
| `message` | string | Human-readable confirmation prompt to show the user |

### Example response (multi-agent fan-out)

```json
{
  "request_id": "c4971dd8-95fe-4dc6-afff-a27f0b71c613",
  "summary": "Recorded the closed deal with Acme Corp ($12,000), created an onboarding task for the ops team, and drafted a welcome email for your review.",
  "agent_results": [
    {
      "agent_name": "sales_agent",
      "summary": "Recorded the closed deal with Acme Corp worth $12,000 at the 'won' stage.",
      "tool_calls": [
        {
          "tool_name": "crm.create_deal",
          "organization_id": "org-123",
          "agent_name": "sales_agent",
          "request_id": "c4971dd8-95fe-4dc6-afff-a27f0b71c613",
          "input": { "name": "Acme Corp", "value": 12000, "stage": "won" },
          "success": true,
          "duration_ms": 0.05,
          "timestamp": "2026-08-20T04:21:35.247079+00:00"
        }
      ],
      "data": [{ "name": "Acme Corp", "value": 12000.0, "stage": "won", "id": "deal-2", "organization_id": "org-123" }],
      "pending_confirmations": []
    },
    {
      "agent_name": "operations_agent",
      "summary": "Created an onboarding task for Acme Corp.",
      "tool_calls": [
        {
          "tool_name": "tasks.create_task",
          "organization_id": "org-123",
          "agent_name": "operations_agent",
          "request_id": "c4971dd8-95fe-4dc6-afff-a27f0b71c613",
          "input": { "title": "Onboarding: Acme Corp", "description": "Set up account, configure access." },
          "success": true,
          "duration_ms": 0.02,
          "timestamp": "2026-08-20T04:21:35.495008+00:00"
        }
      ],
      "data": [{ "title": "Onboarding: Acme Corp", "id": "task-3", "status": "open", "organization_id": "org-123" }],
      "pending_confirmations": []
    }
  ],
  "pending_confirmations": [],
  "clarifying_question": null
}
```

### No confirmation gate

Every registered tool - including `email.send_message` - executes as soon
as an agent decides to call it, in the same request. Nothing in the
current tool registry is marked `requiresConfirmation`, so
`pending_confirmations` is always `[]`; there's no second round-trip to
approve an action before it happens. The mechanism still exists in the
tool framework (`AgentTool.requires_confirmation`) for a future tool that
needs it, but no tool uses it today.

### Clarifying questions

If the message is ambiguous in a way that would change the outcome, the
orchestrator asks instead of guessing - `agent_results` stays empty and
`clarifying_question` is set (it's also echoed into `summary`):

```json
{
  "request_id": "req-10",
  "summary": "Which customer's deal do you mean - Acme Corp or Beta LLC?",
  "agent_results": [],
  "pending_confirmations": [],
  "clarifying_question": "Which customer's deal do you mean - Acme Corp or Beta LLC?"
}
```

### Errors

| Status | When |
|---|---|
| `401` | `Authorization` header missing, malformed, or the token is invalid/expired/not `HS256` |
| `400` | `allowed_agents` contains an unknown agent name |
| `503` | `OPENAI_API_KEY` or `JWT_ACCESS_SECRET` is not configured |
| `422` | Request body fails validation (e.g. missing `message`), or a file is empty, damaged, password-protected, or has no readable text |
| `400` | More than 5 files, or a malformed multipart body |
| `411` | A file upload without a `Content-Length` header |
| `413` | The upload is over 20 MB |
| `415` | A file is not a supported type |

These are ordinary JSON responses, returned before the stream starts.
Once the stream has started (`200`), a failure arrives as an `error`
event instead (`503` when the model is unavailable or not configured,
`500` for anything unexpected).

---

## POST `/api/v1/recordings/analyze`

The second entry point for the AI agent layer, alongside `/chat`: send it a phone
call or Zoom/meeting transcript and the AI Chief of Staff analyzes it. Unlike
`/chat`, this endpoint **never executes anything** - no tool is called, nothing is
created. It returns a proposal: a list of concrete follow-up tasks (each tied to
one real registered tool, with a body already validated against that tool's own
schema and ready to POST elsewhere - e.g. via `POST /api/v1/agents/{agent_name}/run`
or a future dedicated "execute task" endpoint), plus sentiment analysis, customer
intelligence, and pattern detection.

Requires `Authorization: Bearer <access_token>` - see **Auth** above.
`organization_id`/`user_id` come from the token, not the body.

### Request body

| Field | Type | Required | Description |
|---|---|---|---|
| `transcript` | string | yes | Full call or meeting transcript text |
| `source` | `"call"` \| `"zoom"` \| `"meeting"` | yes | Where this recording came from |
| `participants` | string[] \| null | no | Names of people on the call/meeting |
| `occurred_at` | string (ISO 8601) \| null | no | When the call/meeting happened |

```json
{
  "transcript": "...call transcript text...",
  "source": "zoom",
  "participants": ["Mahbubur", "Sales rep"],
  "occurred_at": "2026-05-06T09:00:00Z"
}
```

### Response `200`

| Field | Type | Description |
|---|---|---|
| `request_id` | string | Id for this analysis run |
| `agents` | string[] | Which specialized agents' domains were relevant to this transcript |
| `tasks` | `ExtractedTask[]` | Proposed follow-up tasks - only ones backed by a real tool with a schema-valid body |
| `sentiment_analysis` | object | `{ "score": { "positive": number, "neutral": number, "negative": number } }`, each out of 100 |
| `customer_intelligence` | object | `{ "health_score": number, "risk_level": string }`, health score out of 100 |
| `pattern_detection` | object | `{ "value_proposition", "pricing_objection", "budget_approval", "market_trends", "follow_up_requests" }`, each out of 100 |

**`ExtractedTask`**

| Field | Type | Description |
|---|---|---|
| `name` | string | Short human-readable task name, e.g. `"Schedule meeting with Mahbubur"` |
| `type` | string | `zoom_meeting`, `meeting`, `regular_task`, `reminder`, `follow_up_email`, `support_ticket`, or `crm_update` |
| `agent_name` | string | Which agent owns this task's tool |
| `tool_name` | string | The exact registered tool (see `GET /api/v1/tools`) this task maps to |
| `required_body` | object | Validated against `tool_name`'s own JSON Schema - a ready-to-POST argument body |
| `risk_level` | `"low"` \| `"medium"` \| `"high"` \| null | Set only when this specific task carries real business risk |

```json
{
  "request_id": "8b3e...",
  "agents": ["operations_agent"],
  "tasks": [
    {
      "name": "Schedule meeting with Mahbubur",
      "type": "zoom_meeting",
      "agent_name": "operations_agent",
      "tool_name": "calendar.create_event",
      "required_body": {
        "title": "Meeting with Mahbubur",
        "start_time": "2026-05-13T10:00:00Z",
        "end_time": "2026-05-13T10:30:00Z"
      },
      "risk_level": null
    }
  ],
  "sentiment_analysis": { "score": { "positive": 70, "neutral": 20, "negative": 10 } },
  "customer_intelligence": { "health_score": 82, "risk_level": "low" },
  "pattern_detection": {
    "value_proposition": 60,
    "pricing_objection": 10,
    "budget_approval": 40,
    "market_trends": 5,
    "follow_up_requests": 75
  }
}
```

### Why tasks can be dropped

A task only ever reaches the response if the model chose a real `tool_name` owned by
the stated `agent_name` (per that agent's tool categories) **and** its
`required_body` validates against that tool's own Pydantic schema. Anything else
(an invented tool, a mismatched agent, a body missing required fields) is silently
dropped rather than surfaced as a broken proposal - this endpoint intentionally
never lets the model post an arbitrary/unvalidated body.

### Errors

| Status | When |
|---|---|
| `401` | `Authorization` header missing, malformed, or the token is invalid/expired/not `HS256` |
| `422` | `transcript` is blank, or the request body fails validation |
| `503` | `OPENAI_API_KEY` or `JWT_ACCESS_SECRET` is not configured |

---

## GET `/api/v1/agents`

List every specialized agent and its routing description (build
instructions §6).

**Response `200`** - `AgentInfo[]`

| Field | Type | Description |
|---|---|---|
| `name` | string | One of `sales_agent`, `operations_agent`, `support_agent`, `marketing_agent`, `strategy_agent`, `design_agent` |
| `display_name` | string \| null | Persona name shown to end users (Stitch, Busy, Classy, Sosi, Dexter, Happy) |
| `gender` | string \| null | Persona gender, where defined |
| `responsibility` | string | One-line routing description (kept in sync with the orchestrator prompt) |
| `tool_categories` | string[] | Tool categories this agent can use |
| `read_only_only` | boolean | `true` only for `strategy_agent` - it is technically restricted to read-only tools |
| `max_tool_calls_per_run` | number | Safety cap on tool calls per run |

```json
[
  {
    "name": "sales_agent",
    "display_name": "Stitch",
    "gender": null,
    "responsibility": "leads, opportunities, pipeline, proposal follow-ups, customer/deal-related follow-through",
    "tool_categories": ["crm", "tasks", "reminders", "email"],
    "read_only_only": false,
    "max_tool_calls_per_run": 6
  },
  {
    "name": "strategy_agent",
    "display_name": "Dexter",
    "gender": "male",
    "responsibility": "executive-level insight: business performance, priorities, opportunity analysis. Read-only; used for briefings and \"how are we doing\" questions, not for taking action",
    "tool_categories": ["crm", "tasks", "support"],
    "read_only_only": true,
    "max_tool_calls_per_run": 6
  }
]
```

Persona names: `sales_agent` = Stitch, `support_agent` = Classy (female),
`operations_agent` = Busy (male), `strategy_agent` = Dexter (male), `design_agent`
= Happy (female), `marketing_agent` = Sosi. These are display metadata only - every
other endpoint (`allowed_agents`, `agent_name` in results, `/agents/{agent_name}/run`,
etc.) still uses the functional identifier (`sales_agent`, not `stitch`).

---

## POST `/api/v1/agents/{agent_name}/run`

Runs **one** specialized agent directly with a task description you
provide, bypassing the orchestrator's routing. Intended for
debugging/testing a single agent in isolation - normal traffic should go
through `POST /api/v1/chat` so the Chief of Staff can route it and produce
a unified summary.

Requires `Authorization: Bearer <access_token>` - see **Auth** above.
`organization_id`/`user_id` come from the token, not the body.

### Path parameters

| Name | Description |
|---|---|
| `agent_name` | One of the names from `GET /api/v1/agents` |

### Request body

| Field | Type | Required | Description |
|---|---|---|---|
| `task` | string | yes | Self-contained task description - the agent will not see any other context |
| `allowed_agents` | string[] \| null | no | If set, the path's `agent_name` must be included or the request is refused (`403`) |

```json
{
  "task": "Create a support ticket: customer cannot log in, priority high"
}
```

### Response `200` - `AgentResult`

Same shape as one entry of `chat`'s `agent_results` (see above).

```json
{
  "agent_name": "support_agent",
  "summary": "Created a high-priority support ticket for the login issue.",
  "tool_calls": [
    {
      "tool_name": "support.create_ticket",
      "organization_id": "org-123",
      "agent_name": "support_agent",
      "request_id": "8f2a...",
      "input": { "subject": "Cannot log in", "description": "Customer reports being unable to log in.", "priority": "high" },
      "success": true,
      "duration_ms": 0.04,
      "timestamp": "2026-08-20T05:00:00Z"
    }
  ],
  "data": [{ "id": "ticket-1", "status": "open", "priority": "high", "organization_id": "org-123" }],
  "pending_confirmations": []
}
```

### Errors

| Status | When |
|---|---|
| `401` | `Authorization` header missing, malformed, or the token is invalid/expired/not `HS256` |
| `404` | `agent_name` isn't a known agent |
| `400` | `allowed_agents` contains an unknown agent name |
| `403` | `allowed_agents` was set and doesn't include the path's `agent_name` |
| `503` | `OPENAI_API_KEY` or `JWT_ACCESS_SECRET` is not configured |

---

## GET `/api/v1/tools`

Lists the full tool registry - every API/integration any agent can call
(build instructions §4), with its JSON Schema.

**Response `200`** - `ToolInfo[]`

| Field | Type | Description |
|---|---|---|
| `name` | string | Dotted name, e.g. `"crm.create_deal"` |
| `description` | string | Shown to the LLM |
| `category` | string | `crm`, `tasks`, `calendar`, `reminders`, `support`, `email`, `meta`, or `meta_support` |
| `requires_confirmation` | boolean | If `true`, never auto-executes. No tool in the registry sets this today - it's a framework capability reserved for future use |
| `read_only` | boolean | If `true`, safe for `strategy_agent` |
| `input_schema` | object | JSON Schema for the tool's arguments |

```json
[
  {
    "name": "email.send_message",
    "description": "Send an email to a customer or contact. Externally visible - only do this when the task explicitly instructs it.",
    "category": "email",
    "requires_confirmation": false,
    "read_only": false,
    "input_schema": {
      "type": "object",
      "properties": {
        "recipient": { "type": "string", "description": "Recipient name or email address" },
        "subject": { "type": "string", "description": "Email subject line" },
        "body": { "type": "string", "description": "Email body" }
      },
      "required": ["recipient", "subject", "body"],
      "additionalProperties": false
    }
  }
]
```

### Full tool list

All tools have `requires_confirmation: false` today.

| Tool | Category | Read-only? |
|---|---|---|
| `crm.create_contact` | crm | |
| `crm.update_contact` | crm | |
| `crm.log_interaction` | crm | |
| `crm.create_deal` | crm | |
| `crm.update_deal_stage` | crm | |
| `crm.list_deals` | crm | yes |
| `crm.list_contacts` | crm | yes |
| `tasks.create_task` | tasks | |
| `tasks.assign_task` | tasks | |
| `tasks.complete_task` | tasks | |
| `tasks.list_open_tasks` | tasks | yes |
| `calendar.create_event` | calendar | |
| `calendar.list_connections` | calendar | yes |
| `calendar.set_default` | calendar | |
| `calendar.list_events` | calendar | yes |
| `calendar.get_event` | calendar | yes |
| `calendar.update_event` | calendar | |
| `calendar.find_availability` | calendar | yes |
| `reminders.schedule_reminder` | reminders | |
| `support.create_ticket` | support | |
| `support.update_ticket_status` | support | |
| `support.list_tickets` | support | yes |
| `email.draft_message` | email | |
| `email.send_message` | email | |
| `meta.get_connection` | meta | yes |
| `meta.get_page_posts` | meta | yes |
| `meta.get_page_insights` | meta | yes |
| `meta.get_page_overview` | meta | yes |
| `meta.get_post_comments` | meta_support | yes |
| `meta.get_page_messages` | meta_support | yes |

---

## GET `/api/v1/tools/agent/{agent_name}`

Same shape as `GET /api/v1/tools`, filtered to the least-privilege subset
one agent actually has access to (for `strategy_agent`, this is further
filtered to only its read-only tools).

```
GET /api/v1/tools/agent/strategy_agent
```

```json
[
  { "name": "crm.list_deals", "category": "crm", "read_only": true, "requires_confirmation": false, "...": "..." },
  { "name": "crm.list_contacts", "category": "crm", "read_only": true, "requires_confirmation": false, "...": "..." },
  { "name": "tasks.list_open_tasks", "category": "tasks", "read_only": true, "requires_confirmation": false, "...": "..." },
  { "name": "support.list_tickets", "category": "support", "read_only": true, "requires_confirmation": false, "...": "..." }
]
```

**Errors:** `404` if `agent_name` is unknown.

---

## GET `/api/v1/memory/{organization_id}/context`

The same context-retrieval call the orchestrator makes before every LLM
turn (build instructions §7).

**Query params:** `query` (string, optional) - text to retrieve relevant context for.

```
GET /api/v1/memory/org-123/context?query=Acme%20Corp
```

```json
{ "organization_id": "org-123", "context": "Business facts: prefers email over calls\nRecent: Recorded the closed deal with Acme Corp ($12,000)..." }
```

---

## GET `/api/v1/memory/{organization_id}/conversations`

**Query params:** `limit` (int, default `20`, 1-200)

**Response `200`** - `ConversationTurnOut[]`, most recent first.

```json
[
  { "input": "I just closed the deal with Acme Corp...", "summary": "Recorded the closed deal...", "timestamp": "2026-08-20T04:21:35Z", "agents": ["sales_agent", "operations_agent"] }
]
```

---

## GET `/api/v1/memory/{organization_id}/facts`

**Response `200`** - `EntityFactOut[]`

```json
[{ "type": "contact", "id": "contact-1", "fact": "prefers email over calls", "timestamp": "2026-08-20T04:00:00Z" }]
```

## POST `/api/v1/memory/{organization_id}/facts`

Store a durable fact about a customer/deal/contact so future agent runs
can recall it.

### Request body

| Field | Type | Required |
|---|---|---|
| `entity_type` | `"customer"` \| `"deal"` \| `"contact"` | yes |
| `entity_id` | string | yes |
| `fact` | string | yes |

```json
{ "entity_type": "contact", "entity_id": "contact-1", "fact": "prefers email over calls" }
```

**Response `200`** - the stored `EntityFactOut`.

---

## GET `/api/v1/memory/{organization_id}/tool-calls`

Full observability trail for every tool invocation - the data source for
ROI/automation metrics (build instructions §9).

**Query params:** `limit` (int, default `100`, 1-1000)

**Response `200`** - `ToolCallLogOut[]`, most recent first (same shape as
`ToolCallLog` above).

---

## GET `/api/v1/briefing/{organization_id}`

Generates the daily executive briefing (build instructions §8) by running
the **strategy_agent** in read-only briefing mode over recent activity.
In production, a scheduled job would call this once per organization each
morning.

**Query params:** `hours` (int, default `24`, 1-720) - lookback window.

**Response `200`** - `DailyBriefingOut`

| Field | Type | Description |
|---|---|---|
| `organization_id` | string | |
| `date` | string (ISO date) | |
| `summary` | string | One or two sentence executive summary |
| `highlights` | `{category, text}[]` | What happened |
| `recommendations` | `{text, related_entity?}[]` | 2-4 concrete next actions |
| `metrics` | `{label, value}[]` | Agent runs, tool calls, open tasks, open tickets, active deals |

```json
{
  "organization_id": "org-123",
  "date": "2026-08-20",
  "summary": "In the last 24 hours, a deal with Acme Corp was closed and an onboarding task was created. One open task and no unresolved tickets remain.",
  "highlights": [
    { "category": "Sales", "text": "Closed a deal with Acme Corp worth $12,000." },
    { "category": "Operations", "text": "Created an onboarding task for Acme Corp." }
  ],
  "recommendations": [
    { "text": "Review the onboarding task for Acme Corp to ensure all steps are covered." },
    { "text": "Follow up with the sales team on any related upsell opportunities." }
  ],
  "metrics": [
    { "label": "Agent runs", "value": 2 },
    { "label": "Tool calls", "value": 2 },
    { "label": "Open tasks", "value": 1 },
    { "label": "Open tickets", "value": 0 },
    { "label": "Active deals", "value": 0 }
  ]
}
```

If `OPENAI_API_KEY` is not configured (or the LLM call fails), this
endpoint still returns `200` with a deterministic, data-only briefing
(no narrative summary) instead of erroring - it never blocks the UI.

---

## Meta (Facebook/Instagram) tools

Like every other integration, Meta is a **tool module**
(`src/tools/meta.py`) that agents call through the normal delegate/
tool-use loop - not a standalone REST surface. It's a thin client for the
Meta integration already implemented on the `mordechaib-backend` service
(`BACKEND_API_URL`, default `https://mordechaib-backend.onrender.com`).
This app never talks to Meta/Facebook/Instagram directly and never issues
its own tokens.

| Tool | Category (→ agent) | Purpose |
|---|---|---|
| `meta.get_connection` | `meta` → marketing_agent | Connection status + connected pages |
| `meta.get_page_posts` | `meta` → marketing_agent | Posts for a page |
| `meta.get_page_insights` | `meta` → marketing_agent | Performance insights/metrics for a page |
| `meta.get_page_overview` | `meta` → marketing_agent | Combined posts/comments/messages/insights for a page |
| `meta.get_post_comments` | `meta_support` → support_agent | Comments on a specific post |
| `meta.get_page_messages` | `meta_support` → support_agent | Direct messages for a page |

All six are read-only and take a `page_id` (and `post_id` for comments),
plus optional filters mirroring the backend's query params: `date` (or
`from_date`+`to_date` together, never combined with `date`), `start_time`/
`end_time`, `timezone_offset`, `limit`, and (insights/overview only)
`metrics`/`period`.

**Auth:** these tools need the *caller's own* JWT, which they get from
`RequestContext.access_token`. Since `POST /api/v1/chat` and
`POST /api/v1/agents/{agent_name}/run` both require a valid bearer token
(see **Auth** at the top of this doc), every request reaching a tool
already carries one. The tool still checks defensively and returns a
normal tool failure - "No authenticated Meta session for this request..."
- rather than making an unauthenticated call, in case `ToolContext` is
ever constructed some other way (e.g. directly in tests).

Backend error responses (`403`, etc.) are surfaced as the tool's `error`
field as-is; connectivity failures are reported as a tool failure rather
than raising.

`meta.get_connection` response shape (`data.metadata.pages[]`):

```json
{
  "data": {
    "metadata": {
      "pages": [
        { "id": "123", "name": "My Page", "instagramBusinessAccount": null }
      ]
    }
  }
}
```

---

## Guardrails implemented (build instructions §10)

- **Agent access control** - `allowed_agents` on `/chat` and
  `/agents/{agent_name}/run` restricts a request to a subset of agents;
  omitted = every agent allowed (default).
- **Scoped tool access** - each agent only sees its category's tools;
  `strategy_agent` is further hard-restricted to read-only tools at the
  registry level (not just prompt-level).
- **Max tool-call cap** - 6 tool calls per agent run by default
  (`MAX_TOOL_CALLS_PER_AGENT_RUN`).
- **Multi-tenant isolation** - every tool call requires `organization_id`
  and the mock data store filters strictly by it (see
  `tests/test_noltra_ai.py::test_tenant_isolation`).
- **Input validation** - every tool's arguments are validated against a
  strict Pydantic schema (`extra="forbid"`) before execution.
- **Full audit logging** - every tool call, success or failure, is logged
  with input, duration, and timestamp (`GET /api/v1/memory/{org}/tool-calls`).
