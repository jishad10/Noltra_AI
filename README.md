# Noltra AI Agent System

The AI agent layer for Noltra: an AI Chief of Staff orchestrator, six
specialized agents, a pluggable tool/API framework, a memory/business
context store, and a daily executive briefing generator - exposed over a
FastAPI HTTP API. Built from [NOLTRA_AI_AGENT_INSTRUCTIONS.md](NOLTRA_AI_AGENT_INSTRUCTIONS.md).

LLM provider: OpenAI (Chat Completions API, native function calling).

## Run it

```bash
uv sync
cp .env.example .env   # then fill in OPENAI_API_KEY
uv run main.py          # or: uv run uvicorn app.main:app --reload
```

The API is then live at `http://localhost:8000`, with interactive docs at
`http://localhost:8000/docs`. See [`API_REFERENCE.md`](API_REFERENCE.md)
for every endpoint's request/response shape and example payloads.

## Test

```bash
uv run pytest
```

Tests never call the real OpenAI API - a `ScriptedLLM` test double
(`tests/fakes.py`) drives the same tool-use loop deterministically.

## Backend AI gateway integration

Set `AI_ACTIONS_SHARED_SECRET` to the same service-to-service secret used by
the backend. The AI service exposes `POST /api/v1/ai/jobs/analyze-source` for
backend-created call/meeting jobs. It accepts only a job, organization, agent,
and source reference; it does not accept a transcript, user JWT, or provider
credential.

For a job, the service reads only these backend-owned endpoints using that
secret and `x-organization-id`:

- `GET /internal/ai/sources/{sourceType}/{sourceId}/context`
- `GET /internal/ai/organizations/{organizationId}/context`
- `POST /internal/ai/jobs/{jobId}/events`
- `POST /api/v1/ai-actions/proposals`

The returned analysis is converted only into `CREATE_TASK` and
`SCHEDULE_MEETING` proposals. It never calls task, calendar, CRM, email, or
meeting-creation endpoints. The backend remains responsible for validation,
approval, execution, and audit storage. Agent liveness and run progress may be
forwarded through `POST /api/v1/ai/agents/{agentId}/heartbeat` and
`POST /api/v1/ai/jobs/{jobId}/events`.

## Chief-of-Staff chat and briefing integration

The browser UI should call the backend's User APIs for conversations, messages,
briefing lists, decisions, proposals, metrics, and notifications. The backend
then invokes these service-authenticated worker endpoints:

| AI worker endpoint | Writes back to the backend |
| --- | --- |
| `POST /api/v1/ai/chief-of-staff/reply` | AI message response and Agent Run events |
| `POST /api/v1/ai/chief-of-staff/briefings` | Executive briefing, AI-derived metrics, and Agent Run events |

Both require `x-ai-actions-secret` and accept only backend-owned IDs and
periods, never browser text or a user JWT. The chat UI renders stored
conversation replies, while cards for decisions, action proposals, metrics,
notifications, and briefing sections are read from backend User APIs. This
keeps approvals and execution state backend-authoritative.

## Layout

```
/src            Core AI agent library (framework-agnostic)
  tools/        Pluggable tool/API framework - one module per provider
  agents.py     Specialized agent definitions + shared tool-use runner
  orchestrator.py  AI Chief of Staff
  memory.py     Business context / conversation memory store
  briefing.py   Daily executive briefing generator
  llm.py        LLM client + shared tool-use loop
/app            FastAPI HTTP layer over /src
tests/          pytest suite (unit + FastAPI TestClient)
```
