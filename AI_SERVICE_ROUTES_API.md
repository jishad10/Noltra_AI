# Noltra AI Service Routes API

Base URL: `{AI_SERVICE_URL}`

This file contains only routes exposed by this repository under `app/routers`.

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

```json
// request
{
  "message": "Create a task to prepare onboarding",
  "agent": "Laura",
  "allowed_agents": ["operations_agent"]
}

// response
{
  "request_id": "uuid",
  "summary": "The onboarding task has been created.",
  "agent_results": [
    {
      "agent_name": "operations_agent",
      "summary": "Created the onboarding task.",
      "tool_calls": [
        {
          "tool_name": "tasks.create_task",
          "organization_id": "org-id",
          "agent_name": "operations_agent",
          "request_id": "uuid",
          "input": { "title": "Prepare onboarding" },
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

## AI service gateway routes

All routes below require `x-ai-actions-secret`.

### `POST /api/v1/ai/jobs/analyze-source`

```json
// request
{
  "schemaVersion": "1.0",
  "jobId": "job-1",
  "organizationId": "org-1",
  "agent": { "id": "operations-agent", "name": "Operations Agent" },
  "source": { "type": "ZOOM_MEETING", "id": "meeting-1" },
  "generatedAt": "2026-09-09T10:00:00Z",
  "idempotencyKey": "job-1"
}

// response
{
  "job_id": "job-1",
  "organization_id": "org-1",
  "source": { "type": "ZOOM_MEETING", "id": "meeting-1" },
  "analysis": { "request_id": "uuid", "agents": [], "tasks": [],
    "sentiment_analysis": { "score": { "positive": 0, "neutral": 0, "negative": 0 } },
    "customer_intelligence": { "health_score": 0, "risk_level": "low" },
    "pattern_detection": { "value_proposition": 0, "pricing_objection": 0, "budget_approval": 0, "market_trends": 0, "follow_up_requests": 0 } },
  "submitted_proposals": [{ "proposal_id": "job-1-proposal-1", "action_type": "CREATE_TASK", "backend_result": {} }]
}
```

`source.type`: `CALL_AUDIO`, `CALL_TRANSCRIPT`, `ZOOM_MEETING`,
`GOOGLE_MEET`, or `CHAT_MESSAGE`.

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

### `POST /api/v1/ai/chief-of-staff/briefings`

```json
// request
{
  "organizationId": "org-1",
  "briefingId": "weekly-2026-09-09",
  "type": "WEEKLY",
  "periodStart": "2026-09-02T00:00:00.000Z",
  "periodEnd": "2026-09-09T23:59:59.999Z",
  "runId": "briefing-weekly-2026-09-09"
}

// response
{ "briefing_id": "weekly-2026-09-09", "backend_result": {} }
```

`type`: `DAILY`, `TEAM_CHALLENGES`, or `WEEKLY`.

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
