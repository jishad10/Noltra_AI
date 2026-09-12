# AI Backend Changes — Response to the MVP API Contract

This is the AI Backend's response to your "AI Backend MVP API Contract" handoff.
Every blocker and required item in your readiness table has been implemented. This
file describes exactly what changed, call-by-call, plus two spots where your
contract's own example is ambiguous and I had to make a judgment call — please
check those against how Main Backend will actually behave.

Full request/response shapes are in [`AI_SERVICE_ROUTES_API.md`](./AI_SERVICE_ROUTES_API.md)
(source of truth for the wire format) and [`API_REFERENCE.md`](./API_REFERENCE.md)
(full service reference, all routes). Code: [`app/routers/ai_jobs.py`](./app/routers/ai_jobs.py)
and [`app/schemas.py`](./app/schemas.py).

## Readiness checklist — status

| Priority | Item | Status |
| --- | --- | --- |
| Blocker | `analyze-source` returns top-level `requestId` and `actions` | Done |
| Blocker | Remove `submitted_proposals` and all Main Backend write callbacks | Done |
| Blocker | Accept and analyze inline `context` | Done |
| Blocker | Add `/api/v1/ai/actions/refine` | Done |
| Blocker | Emit only `CREATE_TASK` and `SCHEDULE_MEETING` | Done (unchanged — was already the case) |
| Required | Strict ISO-8601 datetimes or ask clarification | Done |
| Required | Preserve `actionId`/`actionType` during refinement | Done |
| Optional later | Execution-result feedback route | Added as a no-op stub (see below) |

## 1. `POST /api/v1/ai/jobs/analyze-source` — rewritten

**Before:** accepted only `{schemaVersion, jobId, organizationId, agent, source}`,
fetched the transcript and org data itself from `/internal/ai/sources/...` and
`/internal/ai/organizations/...`, POSTed each extracted task straight to
`/api/v1/ai-actions/proposals`, and reported job-event callbacks before/after. The
response was `{job_id, organization_id, source, analysis, submitted_proposals}`
(snake_case, with a `backend_result` echoed back per proposal).

**Now:** the request also carries `context` inline (`organization`, `meeting`,
`transcript` — the shape from your doc). The route does not call the backend at
all — no source-context fetch, no organization-context fetch, no job-event, no
proposal POST. It reads `context.transcript.text`, runs the same analysis model,
and returns:

```json
{
  "requestId": "source-zoom_meeting-meeting-1",
  "source": { "type": "ZOOM_MEETING", "id": "meeting-1" },
  "actions": [
    {
      "actionId": "source-zoom_meeting-meeting-1-task-001",
      "actionType": "CREATE_TASK",
      "proposedByAgent": { "id": "operations-agent", "name": "Layla", "type": "OPERATIONS" },
      "payload": { "title": "Send revised proposal", "priority": "MEDIUM" },
      "confidence": 0.8,
      "riskLevel": null,
      "evidence": []
    }
  ],
  "analysis": {
    "sentimentAnalysis": { "score": { "positive": 40, "neutral": 50, "negative": 10 } },
    "customerIntelligence": { "healthScore": 80, "riskLevel": "LOW" },
    "patternDetection": { "valueProposition": 0, "pricingObjection": 0, "budgetApproval": 0, "marketTrends": 0, "followUpRequests": 80 }
  }
}
```

Notes:

- `requestId` is your request's `jobId`, echoed verbatim, as your contract specifies.
- `actionId` is deterministic: `{jobId}-task-{seq}` / `{jobId}-meeting-{seq}`,
  zero-padded to 3 digits, stable on retry — matches your example's
  `...-task-001` / `...-meeting-001` pattern.
- `proposedByAgent` now always carries `id`, `name`, **and** `type` (the request's
  `agent.type` is required and echoed straight through).
- `analysis` is always present, camelCase, with `customerIntelligence.riskLevel`
  normalized to uppercase.
- Only `CREATE_TASK` and `SCHEDULE_MEETING` are ever produced; CRM/email/support/
  reminder-shaped extractions are silently dropped, as before.

### Date/time handling

The analysis prompt now explicitly instructs the model to compute **absolute**
ISO-8601 timestamps from the meeting's `occurredAt` and the organization's
timezone, and to never emit a relative phrase ("tomorrow", "3 PM"). On top of
that, the route itself validates every date/time value with a strict ISO-8601
check before it's allowed into a payload:

- `CREATE_TASK.dueDate` is optional — if it isn't strict ISO-8601, it's simply
  omitted from the payload (no clarification needed, per your action-payload rules).
- `SCHEDULE_MEETING.startsAt` is required for a "ready" meeting — if it isn't
  strict ISO-8601, the action is returned with `clarificationQuestions` (asking
  for date, time, and timezone) instead of a guessed `startsAt`, exactly as your
  doc describes for ambiguous scheduling data.

## 2. `POST /api/v1/ai/actions/refine` — new route

Implemented per your spec: accepts `{requestId, proposal, clarification}` and
returns `{action: {...}}`, preserving `actionId` and `actionType`. Internally it
asks the model to resolve the new answer (merged with `proposal.clarificationAnswers`)
into payload fields, with the same strict-ISO-8601 guard as above — any date/time
value the model returns that isn't strict ISO-8601 is dropped rather than trusted.
If a required field is still missing after that, the response carries a fresh
`clarificationQuestions` list instead of a half-finished payload, per your "may
return another clarification list" rule.

**Two things worth flagging**, because your contract's own example is ambiguous
here and I had to make a call:

1. **`actionId` isn't in your example request.** Your sample `proposal` object has
   `id` (the backend's proposal DB id) and `requestId`, but no `actionId`. Since
   the response must "preserve the original actionId," I added an *optional*
   `actionId` field to the `proposal` object — if you send it, it's echoed back
   as-is; if you omit it (like your example does), we reconstruct it as
   `{requestId}-{task|meeting}-001`. That only matches the original id correctly
   when there's exactly one action of that type per request. **If a single
   analyze-source call can ever produce more than one `SCHEDULE_MEETING` (or more
   than one `CREATE_TASK`) action, please start sending `actionId` explicitly in
   the refine request** — otherwise refine could silently reconstruct the wrong id.

2. **Your example implies more date-resolution than this endpoint can actually do
   with the data you're sending.** In your sample, the answer to the "start time"
   question is `"3:00 PM"`, and the resolved `startsAt` comes back as
   `"2026-09-15T15:00:00.000Z"` — but no date (`2026-09-15`) appears anywhere in
   the refine request (no transcript, no `occurredAt`, nothing in `payload`).
   `/actions/refine` is intentionally stateless — it only uses what's in
   `proposal.payload` and `clarificationAnswers` — so it cannot fabricate a date
   that was never provided. **Given the same input your example shows, our
   implementation will ask a follow-up clarification question for the date**
   rather than invent one. If you want single-round-trip resolution like your
   example, either:
   - have the CEO's UI collect a full date **and** time in one answer (or ask two
     separate clarification questions — one `DATE`, one `TIME`), or
   - pass a reference date (e.g. the original `occurredAt`) in the refine request
     so a bare time can be resolved against it.

   Either way works on our side; we just need one of them to avoid an extra round
   trip for something like "3 PM" with no date context.

## 3. Removed from `analyze-source`

- `submitted_proposals` (and the `backend_result` it carried) — gone entirely.
- The `POST /api/v1/ai-actions/proposals` callback — no longer called from this route.
- The `GET /internal/ai/sources/{sourceType}/{sourceId}/context` and
  `GET /internal/ai/organizations/{organizationId}/context` reads — no longer
  called from this route (its data now comes from `context` in the request body).
- The `POST /internal/ai/jobs/{jobId}/events` RUNNING/COMPLETED calls around this
  route — removed, since the route is now a single synchronous call with no
  side effects to report.

None of this touches `/api/v1/ai/chief-of-staff/reply` or
`/api/v1/ai/chief-of-staff/briefings` — your doc marks Chief-of-Staff as a
separate feature not required for this E2E, so those two still call the backend
exactly as before (message/response storage, briefing storage, agent-run events).

## 4. `POST /api/v1/ai/actions/execution-results` — added as a stub

Added per your "Optional later" row so the route exists and won't 404 once you
start calling it. Right now it just validates the shape and acknowledges receipt
(`{"received": true, "requestId": ..., "actionId": ...}`) — there's no
execution-result store yet since nothing calls this route today. Let me know when
you're ready to wire this up for real and I'll add persistence/consumption on our side.

## 5. Auth — no change needed, one naming note

The header is already `x-ai-actions-secret` on both sides, matching your doc. The
only difference is internal: our env var is named `AI_ACTIONS_SHARED_SECRET`
(yours is `AI_SERVICE_SHARED_SECRET` in the doc) — since only the header value
has to match between deployments, not the variable name, this needs no code
change on either side. Just make sure the *value* you put in your
`AI_SERVICE_SHARED_SECRET` is exactly what we put in `AI_ACTIONS_SHARED_SECRET`.

## 6. Legacy routes — unchanged, as your doc directs

- `POST /api/v1/recordings/analyze` — kept as-is for manual/debug use; not called
  by Main Backend.
- `POST /api/v1/ai/chief-of-staff/reply`, `POST /api/v1/ai/chief-of-staff/briefings`
  — unchanged (separate feature).
- `POST /api/v1/ai/agents/{agentId}/heartbeat`, `POST /api/v1/ai/jobs/{jobId}/events`
  — unchanged, still optional observability, still not consumed by Main Backend.

## Tests

`tests/test_ai_jobs.py` now covers: `analyze-source` with inline context producing
a ready `SCHEDULE_MEETING` action, `analyze-source` producing a
`clarificationQuestions` action when the meeting time is ambiguous, `actions/refine`
resolving a clarification into a finished payload, and `actions/refine` re-asking
when the answer is still incomplete (the "3 PM with no date" case from point 2
above). Full suite: `uv run pytest` — 58 passed.

## What I need from you

1. Confirm whether a single `analyze-source` call can produce more than one action
   of the same type (multiple meetings, multiple tasks) — if so, start sending
   `actionId` explicitly on `actions/refine` requests (point 1 above).
2. Decide how you want to handle date-only-partial answers on `actions/refine`
   (point 2 above) — two-question split, or a reference date in the request.
3. Send over your current Main Backend code/route handlers for `analyze-source`,
   `actions/refine`, and the proposal-creation path so I can double check the
   field names and enums line up exactly (`AgentCategory`, `ActionType`,
   `riskLevel` casing, etc.) on both sides before we run an end-to-end test.
