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

Set `AI_ACTIONS_SHARED_SECRET` to the same service-to-service secret the backend
sends as `x-ai-actions-secret`. `POST /api/v1/ai/jobs/analyze-source` is a pure,
stateless analysis call: the backend sends the job/source reference plus bounded
`context` (organization, requester, effective timezone, meeting, and transcript
data) inline in the request body - there is no `agent` field, since the backend
does not choose or assign one - and the AI service returns `requestId`, `source`,
`actions`, and `analysis` as raw JSON in the same response. It never fetches source
or organization data itself, and it never calls back into the backend to submit a
proposal, task, meeting, or job event. `POST /api/v1/ai/actions/refine` is the
same shape of stateless call for resolving one clarification answer into an
action's payload, and always preserves the original `proposedByAgent` snapshot.

Returned actions are only ever `CREATE_TASK` or `SCHEDULE_MEETING`, and each one's
`proposedByAgent` is selected by this service's master agent from a local,
durable **agent catalog** synchronized from the backend (see
[`src/agent_catalog.py`](src/agent_catalog.py) and the "Agent catalog
synchronization" section of
[`AI_SERVICE_ROUTES_API.md`](AI_SERVICE_ROUTES_API.md)) - never invented, and
never assigned by the backend. If no `ACTIVE` agent is synchronized yet for an
organization, the corresponding action is simply dropped rather than sent with a
fabricated identity.

This service never calls task, calendar, CRM, email, or meeting-creation endpoints
itself - the backend remains responsible for validating a payload, running the
approval/clarification flow, executing the resulting Task/Meeting, and audit
storage. Agent liveness and run progress may still be forwarded through
`POST /api/v1/ai/agents/{agentId}/heartbeat` and
`POST /api/v1/ai/jobs/{jobId}/events`, but the backend does not currently
consume either.

## Chief-of-Staff chat and briefing integration

The browser UI should call the backend's User APIs for conversations, messages,
briefing lists, decisions, proposals, metrics, and notifications. The backend
then invokes these service-authenticated worker endpoints:

| AI worker endpoint | Writes back to the backend |
| --- | --- |
| `POST /api/v1/ai/briefings/generate` | Nothing: returns the briefing as raw JSON for the backend to validate and persist |
| `POST /api/v1/ai/chat` | Nothing: returns one chat turn (reply + `MESSAGE`, `CLARIFICATION`, `TASK_PROPOSAL`, `MEETING_PROPOSAL`, or `CRM_RECORD_UPDATE_PROPOSAL`) as JSON or a Server-Sent Events stream, with optional files - see [AI_CHAT_API.md](AI_CHAT_API.md) |

Both require `x-ai-actions-secret`; a user JWT never authenticates them. The one
use of the organizer's own token is `/ai/chat` reading the organizer's dashboards
(ROI, tasks, AI workforce, CRM revenue) through the backend's existing organizer
routes when the backend forwards it with a streamed turn - verified, read-only,
never stored (AI_CHAT_API.md §1 and §4C).
`/ai/chat` receives the organizer's message, recent history, and pending drafts
from the backend; it may read one bounded page of older history from the
backend's `olderMessagesPath`, but it never creates a task or meeting - a
proposal is only ever prepared for the organizer to review and approve. Turns are
idempotent per `idempotencyKey` in a durable store: Redis when `REDIS_URL` is set
(shared by replicas on every host), otherwise SQLite on the data volume (`CHAT_IDEMPOTENCY_*`).
The briefing endpoint receives an authorized fact envelope from the backend and
uses only those facts. The chat UI renders stored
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
  executive_briefing.py  Main Backend executive briefing pipeline (briefings/generate)
  briefing_contract.py   Briefing section registry + final response validator
  briefing_idempotency.py  Durable idempotency stores for briefings and chat turns (SQLite, or Redis via REDIS_URL)
  chat_turn.py  Main Backend AI chat turn pipeline (ai/chat)
  chat_history.py  Bounded older-history page loader for chat turns
  llm.py        LLM client + shared tool-use loop
  agent_catalog.py  Local durable read model of the backend's agent catalog (§0)
/app            FastAPI HTTP layer over /src
tests/          pytest suite (unit + FastAPI TestClient)
```
