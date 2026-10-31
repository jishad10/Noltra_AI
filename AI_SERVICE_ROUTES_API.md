# Noltra AI Service Routes API

Base URL: `{AI_SERVICE_URL}`

This file contains only routes exposed by this repository under `app/routers`.

> For the Main Backend integration routes (`/api/v1/ai/jobs/analyze-source`,
> `/api/v1/ai/actions/refine`, `/api/v1/ai/agents/events`), the authoritative
> reference is [AI_BACKEND_INTEGRATION_API.md](AI_BACKEND_INTEGRATION_API.md).
> Those three routes accept only `x-ai-actions-secret`; the sections for them below
> predate the reviewed contract.

## Authentication

| Route group | Required header |
| --- | --- |
| `/api/v1/chat`, `/api/v1/agents/{agent_name}/run`, `/api/v1/recordings/analyze` | `Authorization: Bearer <access-token>` |
| `/api/v1/ai/*` | `x-ai-actions-secret: <AI_ACTIONS_SHARED_SECRET>` |
| Health, agent list, tools, memory, briefing | No route-level authentication in this service |

---

## Health

### `GET /health`

```json
{
  "status": "ok",
  "llm_provider": "openai",
  "llm_model": "gpt-4o",
  "llm_configured": true
}
```

---

## Chat

### `POST /api/v1/chat`

**This route is read-only.** Agents may look things up but cannot create, update, or
send anything - every mutating tool is withheld from the model *and* refused if called
anyway. A Task or Meeting is only ever created by an OWNER/ADMIN approving a stored
action proposal, so no chat message can bypass that approval. Asking chat to "create a
task" therefore returns an explanation, not a task.

To attach PDF, DOCX, or image files, send `multipart/form-data` with the same fields
plus `files` - see API_REFERENCE.md.

```json
// request
{
  "message": "What onboarding work is still open?",
  "agent": "Laura",
  "allowed_agents": ["operations_agent"]
}

// final `result` event data (the response is streamed as Server-Sent Events -
// see API_REFERENCE.md for the `activity`, `text_delta`, `text_reset`, and `error` events)
{
  "request_id": "uuid",
  "summary": "Two onboarding tasks are still open.",
  "agent_results": [
    {
      "agent_name": "operations_agent",
      "summary": "Two onboarding tasks are still open.",
      "tool_calls": [
        {
          "tool_name": "tasks.list_open_tasks",
          "organization_id": "org-id",
          "agent_name": "operations_agent",
          "request_id": "uuid",
          "input": {},
          "success": true,
          "duration_ms": 1.2,
          "timestamp": "2026-09-09T10:00:00+00:00"
        }
      ],
      "data": [],
      "pending_confirmations": []
    }
  ],
  "pending_confirmations": [],
  "clarifying_question": null
}
```

| Field | Type | Required |
| --- | --- | --- |
| `message` | string | Yes |
| `agent` | string/null | No. `Laura`/`orchestrator`, a stable agent id, or persona name. |
| `allowed_agents` | string array/null | No. Restricts the eligible specialist agents. |

---

## Agents

### `GET /api/v1/agents`

```json
[
  {
    "name": "sales_agent",
    "display_name": "Stitch",
    "gender": null,
    "responsibility": "Owns sales and CRM work.",
    "tool_categories": ["crm", "email"],
    "read_only_only": false,
    "max_tool_calls_per_run": 6
  }
]
```

### `POST /api/v1/agents/{agent_name}/run`

Read-only, for the same reason as `POST /api/v1/chat` above: closing that route alone
would achieve nothing while this one can still run the same tools.

```json
// request
{
  "task": "Summarize enterprise opportunities.",
  "allowed_agents": ["sales_agent"]
}

// response
{
  "agent_name": "sales_agent",
  "summary": "Three enterprise opportunities are active.",
  "tool_calls": [],
  "data": [],
  "pending_confirmations": []
}
```

| Field | Type | Required |
| --- | --- | --- |
| `task` | string | Yes |
| `allowed_agents` | string array/null | No |

Errors: `404` unknown agent, `403` path agent excluded by `allowed_agents`,
`400` invalid allowed-agent value.

---

## Recording analysis

Kept only for manual/debug analysis; Main Backend does not call this route (it calls
`/api/v1/ai/jobs/analyze-source` below instead, whose `tasks`/`analysis.*` legacy
shape this route still returns has been converted there to `actions`/camelCase).

### `POST /api/v1/recordings/analyze`

```json
// request
{
  "transcript": "Customer: Please send the revised proposal tomorrow.",
  "source": "zoom",
  "participants": ["Customer", "Account Executive"],
  "occurred_at": "2026-09-09T10:00:00Z"
}

// response
{
  "request_id": "uuid",
  "agents": ["sales_agent"],
  "tasks": [
    {
      "name": "Send revised proposal",
      "type": "task",
      "agent_name": "sales_agent",
      "tool_name": "tasks.create_task",
      "required_body": { "title": "Send revised proposal" },
      "risk_level": "medium"
    }
  ],
  "sentiment_analysis": { "score": { "positive": 40, "neutral": 50, "negative": 10 } },
  "customer_intelligence": { "health_score": 80, "risk_level": "low" },
  "pattern_detection": {
    "value_proposition": 0,
    "pricing_objection": 0,
    "budget_approval": 0,
    "market_trends": 0,
    "follow_up_requests": 80
  }
}
```

| Field | Type | Required |
| --- | --- | --- |
| `transcript` | string | Yes |
| `source` | `call` \| `zoom` \| `meeting` | Yes |
| `participants` | string array/null | No |
| `occurred_at` | ISO-8601 string/null | No |

---

## Briefing

### `GET /api/v1/briefing/{organization_id}?hours=24`

`hours` must be from `1` to `720`; default is `24`.

```json
{
  "organization_id": "org-1",
  "date": "2026-09-09",
  "summary": "Noltra recorded 4 agent run(s) in the last 24 hours.",
  "highlights": [{ "category": "sales_agent", "text": "Pipeline review completed." }],
  "recommendations": [{ "text": "Review 2 open support ticket(s)." }],
  "metrics": [{ "label": "Open tasks", "value": 6 }]
}
```

---

## Memory

### `GET /api/v1/memory/{organization_id}/context?query={text}`

```json
{ "organization_id": "org-1", "context": "Relevant stored business context." }
```

### `GET /api/v1/memory/{organization_id}/conversations?limit=20`

`limit`: `1`–`200`.

```json
[{ "input": "Review the pipeline", "summary": "Pipeline summary completed.", "timestamp": "2026-09-09T10:00:00+00:00", "agents": ["sales_agent"] }]
```

### `GET /api/v1/memory/{organization_id}/facts`

```json
[{ "type": "contact", "id": "contact-1", "fact": "prefers email", "timestamp": "2026-09-09T10:00:00+00:00" }]
```

### `POST /api/v1/memory/{organization_id}/facts`

```json
// request
{ "entity_type": "contact", "entity_id": "contact-1", "fact": "prefers email" }

// response
{ "type": "contact", "id": "contact-1", "fact": "prefers email", "timestamp": "2026-09-09T10:00:00+00:00" }
```

`entity_type` is one of `customer`, `deal`, or `contact`.

### `GET /api/v1/memory/{organization_id}/tool-calls?limit=100`

`limit`: `1`–`1000`.

```json
[
  {
    "tool_name": "crm.list_deals",
    "organization_id": "org-1",
    "agent_name": "sales_agent",
    "request_id": "uuid",
    "input": {},
    "success": true,
    "duration_ms": 2.5,
    "timestamp": "2026-09-09T10:00:00+00:00"
  }
]
```

---

## Tool registry routes

### `GET /api/v1/tools`

```json
[
  {
    "name": "tasks.create_task",
    "description": "Create a task.",
    "category": "tasks",
    "requires_confirmation": false,
    "read_only": false,
    "input_schema": { "type": "object", "properties": {} }
  }
]
```

### `GET /api/v1/tools/agent/{agent_name}`

Returns the same object array scoped to one agent. Returns `404` for an unknown
agent.

---

## Agent catalog synchronization (contract §0)

Ownership: the Main Backend `agents` collection is the source of truth; this
service keeps a durable local read model (a JSON file at `AGENT_CATALOG_STORE_PATH`,
default `data/agent_catalog.json`) that it populates two ways:

- **Bootstrap/reconciliation** - this service calls
  `GET {BACKEND_API_URL}{MAIN_BACKEND_AGENT_CATALOG_PATH}` (default path
  `/api/v1/ai-internal/agents`, paginated via `cursor`/`nextCursor`) with
  `x-ai-actions-secret`, at startup and every `AGENT_CATALOG_RECONCILE_INTERVAL_SECONDS`
  (default 900s). Reads `data.items`/`data.nextCursor` from the standard
  `{success, data}` envelope. Enabled via `AGENT_CATALOG_AUTO_BOOTSTRAP=true` now
  that Main Backend has shipped the endpoint. While this is `true`, the catalog is
  not "ready" until the first bootstrap actually succeeds - `analyze-source` returns
  a retryable `503` in the meantime instead of a misleadingly-empty `actions: []`,
  since pre-existing agents may never have produced an incremental event.
- **Incremental events** - Main Backend calls the route below on every agent
  create/update/disable/reactivate.

### `POST /api/v1/ai/agents/events`

```json
// request
{
  "schemaVersion": "1.0",
  "eventId": "agent-66cc9bdfa847ea856c7b41a1-v3",
  "eventType": "AGENT_UPSERTED",
  "organizationId": "66cc9bdfa847ea856c7b41d1",
  "agent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS", "status": "ACTIVE", "version": 3 },
  "occurredAt": "2026-09-12T10:00:00.000Z"
}

// response
{ "eventId": "agent-66cc9bdfa847ea856c7b41a1-v3", "accepted": true }
```

`eventType`: `AGENT_UPSERTED`, `AGENT_DISABLED`, or `AGENT_ACTIVATED`. Always
idempotent - a retried `eventId`, or an `agent.version` not newer than what's
already applied, is accepted (`200`) with no change, so Main Backend can always
safely retry delivery. A `DISABLED` agent stays in the catalog for identity/history
but is excluded from every future `proposedByAgent` selection below.

## AI service gateway routes

All routes below require `x-ai-actions-secret`.

### `POST /api/v1/ai/jobs/analyze-source`

Pure analysis: reads `context` inline and returns raw JSON only. This route never
calls back into the Main Backend - no job-event, proposal, or write callback is made.
There is no `agent` field in the request - Main Backend does not choose or assign an
agent; this service's master agent/orchestrator selects each action's
`proposedByAgent` from the synchronized catalog above.

```json
// request
{
  "schemaVersion": "1.0",
  "jobId": "source-zoom_meeting-meeting-1",
  "idempotencyKey": "source-zoom_meeting-meeting-1",
  "organizationId": "org-1",
  "source": { "type": "ZOOM_MEETING", "id": "meeting-1" },
  "context": {
    "organizationId": "org-1",
    "source": { "type": "ZOOM_MEETING", "id": "meeting-1" },
    "occurredAt": "2026-09-10T09:30:00.000Z",
    "organization": { "organizationId": "org-1", "name": "Example Ltd.", "timezone": "Asia/Dhaka" },
    "requester": { "userId": "66cc9bdfa847ea856c7b41d5", "name": "Rifat Hossain", "timezone": "America/New_York" },
    "effectiveTimezone": "America/New_York",
    "meeting": { "platform": "ZOOM", "participants": ["Customer", "Account Executive"], "transcriptAvailable": true },
    "transcript": { "text": "Customer: Please send the revised proposal tomorrow.", "segments": [], "wordCount": 8 }
  },
  "generatedAt": "2026-09-10T10:00:00.000Z"
}

// response
{
  "requestId": "source-zoom_meeting-meeting-1",
  "source": { "type": "ZOOM_MEETING", "id": "meeting-1" },
  "actions": [
    {
      "actionId": "source-zoom_meeting-meeting-1-task-001",
      "actionType": "CREATE_TASK",
      "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
      "payload": { "title": "Send revised proposal", "priority": "MEDIUM" },
      "confidence": 0.8,
      "evidence": []
    }
  ],
  "analysis": {
    "summary": "The customer asked for a revised proposal.",
    "overallConfidence": 0.8,
    "sentimentAnalysis": { "score": { "positive": 40, "neutral": 50, "negative": 10 } },
    "customerIntelligence": { "healthScore": 80, "riskLevel": "LOW" },
    "patternDetection": { "followUpRequests": 80 },
    "classifiedSegments": []
  }
}
```

`source.type`: `CALL_AUDIO`, `CALL_TRANSCRIPT`, `ZOOM_MEETING`, `GOOGLE_MEET`, or
`USER_MESSAGE`. `context` is bounded data prepared by Main Backend; this service
uses it directly and never calls back for source or organization context. Only
`CREATE_TASK` and `SCHEDULE_MEETING` actions are emitted; there is no action-level
`riskLevel` field (use `payload.priority` and `analysis.customerIntelligence.riskLevel`
instead). `actionId` is deterministic: `{jobId}-task-{seq}` / `{jobId}-meeting-{seq}`,
zero-padded to 3 digits, stable on retry.

`context.effectiveTimezone` (Main Backend's resolved default: the requester's IANA
timezone, else the organization's) is the only timezone this service uses to
interpret relative dates - it never hard-codes `Asia/Dhaka`, UTC, or its own server
timezone. A `SCHEDULE_MEETING` action whose start time or timezone could not be
resolved is returned with `clarificationQuestions` instead of a guess;
`CREATE_TASK.dueDate` is simply omitted when ambiguous, since it is optional.

`analysis.patternDetection` only includes signals the model could meaningfully
evaluate - a missing key means "not evaluated", `0` means "evaluated, absent".
`analysis.classifiedSegments` (max 500) tags notable transcript excerpts as
`OBJECTION`, `COMMITMENT`, or `ACTION_ITEM`.

If no `ACTIVE` agent exists yet in the synchronized catalog for this organization
(and category), the corresponding action is dropped entirely rather than sent with
an invented `proposedByAgent` - send at least one `AGENT_UPSERTED` event (or wait
for bootstrap) for an organization before expecting task/meeting proposals for it.
This is distinct from a cold start: while `AGENT_CATALOG_AUTO_BOOTSTRAP=true` and
the catalog has never completed a bootstrap, the route returns `503` (retryable)
instead - an empty `actions: []` from this route always means "no action detected
for organizations whose catalog is loaded", never "still loading".

### `POST /api/v1/ai/actions/refine`

Resolves one clarification answer into an action's payload. Preserves the original
`actionId`, `actionType`, **and** `proposedByAgent` snapshot exactly as received -
it never reassigns the agent from the catalog, even if the catalog changed after
the draft was created. May return another `clarificationQuestions` list if the
answer is still incomplete - this endpoint is stateless, so every fact needed to
resolve the answer must be present in `proposal` (its `payload`, `clarificationQuestions`,
and accumulated `clarificationAnswers`); it never calls back into the Main Backend.

`proposal.actionId` is optional. When it's absent, this service extracts it from
`proposal.proposalId` (`{requestId}:{actionId}`) instead - it never guesses a `-001`
sequence, since that breaks the moment a source produces more than one action of the
same type. If neither is present and derivable, the request is rejected with `422`
rather than resolved against a guessed id.

Any date/time in the answer (e.g. "3:00 PM Asia/Dhaka") is converted to UTC by this
service itself using the platform timezone database - never by asking the model to
compute the arithmetic - so DST and offset math (a Dhaka UTC+6 3:00 PM is 09:00 UTC,
not 15:00 UTC) is always correct regardless of what the model outputs.

```json
// request
{
  "requestId": "source-zoom_meeting-meeting-1",
  "proposal": {
    "id": "66dd9bdfa847ea856c7b41d2",
    "proposalId": "source-zoom_meeting-meeting-1:source-zoom_meeting-meeting-1-meeting-002",
    "requestId": "source-zoom_meeting-meeting-1",
    "actionType": "SCHEDULE_MEETING",
    "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
    "source": { "type": "ZOOM_MEETING", "id": "meeting-1" },
    "payload": { "platform": "ZOOM", "title": "Project follow-up meeting", "timezone": "Asia/Dhaka" },
    "clarificationQuestions": [
      { "id": "meeting-start-time", "field": "startsAt", "question": "What time should the meeting start?", "inputType": "time", "required": true }
    ],
    "clarificationAnswers": {}
  },
  "clarification": { "questionId": "meeting-start-time", "answer": "September 15, 2026 at 3:00 PM Asia/Dhaka" }
}

// response
{
  "action": {
    "actionId": "source-zoom_meeting-meeting-1-meeting-002",
    "actionType": "SCHEDULE_MEETING",
    "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
    "payload": {
      "platform": "ZOOM", "title": "Project follow-up meeting", "startsAt": "2026-09-15T09:00:00.000Z",
      "durationMinutes": 30, "timezone": "Asia/Dhaka", "invitees": [], "sendBot": true
    },
    "confidence": 0.91,
    "evidence": []
  }
}
```

Because this endpoint never re-fetches transcript/date context, an
answer that supplies only a time (e.g. `"3:00 PM"`, with no date) is returned as a
new `clarificationQuestions` entry asking for the date, rather than guessing one -
see `MAIN_BACKEND_CHANGES.md` for the implication this has for what Main Backend
should send back on a second round-trip.

### `POST /api/v1/ai/actions/execution-results` (optional, not yet called by Main Backend)

Accepted for forward compatibility only; this service has no execution-result store
in this MVP and simply acknowledges receipt.

```json
// request
{
  "requestId": "source-zoom_meeting-meeting-1",
  "proposalId": "66dd9bdfa847ea856c7b41d2",
  "actionId": "source-zoom_meeting-meeting-1-task-001",
  "status": "EXECUTED",
  "target": { "type": "TASK", "id": "66ee9bdfa847ea856c7b41d2" },
  "executedAt": "2026-09-10T10:30:00.000Z"
}

// response
{ "received": true, "requestId": "source-zoom_meeting-meeting-1", "actionId": "source-zoom_meeting-meeting-1-task-001" }
```

### `POST /api/v1/ai/chief-of-staff/reply`

```json
// request
{
  "organizationId": "org-1",
  "messageId": "message-1",
  "responseId": "chat-message-1-response",
  "runId": "chat-message-1",
  "historyLimit": 30
}

// response
{
  "response_id": "chat-message-1-response",
  "run_id": "chat-message-1",
  "content": "Here are the priorities that need your attention today.",
  "agent": { "id": "strategy-agent", "name": "Strategy Agent" },
  "backend_result": {}
}
```

`historyLimit`: `1`–`100`, default `30`.

### `POST /api/v1/ai/briefings/generate`

Chief of Staff executive briefings (`TODAY`, `TEAM_CHALLENGES`, `WEEKLY_REVIEW`).
The authoritative contract is the Main Backend's *AI Backend Executive Briefing
Implementation Handoff*; this is a summary of how this service implements it.

- Auth: `x-ai-actions-secret` only. Missing or wrong secret is `401`.
- Request: the Main Backend fact envelope (`schemaVersion: "1.0"`, `jobId`,
  `idempotencyKey`, `organizationId`, `briefingType`, `period`, `requester`,
  `organization`, `agents`, `agentPolicy`, all 15 `facts` groups, `generatedAt`).
- Response: the raw briefing object (no wrapper): `jobId`, `briefingType`, `period`
  (echoed exactly), `summary`, `trajectory`, `headlineMetrics`, every required
  section in order, `sourceRefs`, `confidence`.
- Only supplied facts are used. `UNAVAILABLE` groups produce empty `UNAVAILABLE`
  sections, never zeros. Proposal decisions are derived from the supplied proposal
  status: `PENDING` -> `APPROVE`, `FAILED` -> `RETRY`, `NEEDS_CLARIFICATION` is
  recommendation-only. Every response passes `src/briefing_contract.validate_response`
  before it is returned.
- Without `OPENAI_API_KEY` the service returns a deterministic, fully grounded
  briefing instead of calling a model.
- Idempotent per `organizationId` + `idempotencyKey` (SQLite at
  `BRIEFING_IDEMPOTENCY_DB_PATH`). Identical replay (ignoring `generatedAt` and
  fact order) returns the stored response; a changed input is `409`; concurrent
  duplicates wait for and return the first result.
- Never calls the Main Backend.

| HTTP | Meaning |
| --- | --- |
| `200` | Raw briefing |
| `400` | Invalid request (body validation; values are never echoed) |
| `401` | Missing/invalid shared secret |
| `409` | `idempotencyKey` reused with different input |
| `408` | Model timeout, or a duplicate still processing (retryable) |
| `429` | Model rate limited (retryable) |
| `500` / `503` | Generation failure / model unavailable (retryable) |

`POST /api/v1/ai/chief-of-staff/briefings` (the legacy `DAILY | TEAM_CHALLENGES |
WEEKLY` route that posted back to the Main Backend) has been removed.

### `POST /api/v1/ai/agents/{agent_id}/heartbeat`

```json
// request
{
  "schemaVersion": "1.0",
  "jobId": "job-1",
  "organizationId": "org-1",
  "status": "ACTIVE",
  "reportedAt": "2026-09-09T10:00:00Z"
}

// response
{}
```

`status`: `ACTIVE`, `IDLE`, `DEGRADED`, or `OFFLINE`.

### `POST /api/v1/ai/jobs/{job_id}/events`

```json
// request
{
  "schemaVersion": "1.0",
  "organizationId": "org-1",
  "agentId": "operations-agent",
  "sourceType": "ZOOM_MEETING",
  "sourceId": "meeting-1",
  "status": "RUNNING",
  "progress": 45,
  "summary": "Extracting owners and due dates",
  "generatedAt": "2026-09-09T10:05:00Z"
}

// response
{}
```

`status`: `QUEUED`, `RUNNING`, `COMPLETED`, or `FAILED`. `progress`: integer
from `0` to `100`.
