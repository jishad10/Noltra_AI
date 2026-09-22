# AI Backend implementation handoff for the Main Backend team

Date: 2026-09-18
AI Backend branch: `tauhid`
Contract implemented: `final_bakend_proposal.md` ("AI Chief of Staff: AI Backend Implementation Contract")

This document describes what the AI Backend now does, verified by tests. It tells the
Main Backend team what to call, what comes back, and what Main Backend still has to
build before chat replies and Executive Briefings can appear in the UI.

All IDs in the examples are **synthetic test IDs** from `tests/cos_fixtures.py`, not
records in any deployed database. In particular, agent `66cc9bdfa847ea856c7b41a1`
("Layla", `CHIEF_OF_STAFF`) exists only in the test catalog. A deployed AI Backend
returns whichever agent your `/api/v1/ai-internal/agents` catalog makes ACTIVE.

---

## 1. What was implemented

| Area | Route | Status |
| --- | --- | --- |
| Chat reply | `POST /api/v1/ai/jobs/analyze-source` | Implemented and tested. Adds optional `assistantMessage` for `source.type = USER_MESSAGE` only. |
| Executive Briefings | `POST /api/v1/ai/briefings/generate` (new) | Implemented and tested for `TODAY`, `TEAM_CHALLENGES`, and `WEEKLY_REVIEW`. |
| Clarification refinement | `POST /api/v1/ai/actions/refine` | Unchanged. New regression test covers a proposal created from chat. |
| Agent catalog events | `POST /api/v1/ai/agents/events` | Unchanged. |
| Relative dates | analyze-source | Fixed. "Today", "tomorrow", and "day after tomorrow" are now resolved from `occurredAt` in the effective timezone, not by the model. |

### How the chat reply is built

- The analysis model call that already existed also writes the conversational part of
  the reply. No second model call is made.
- The AI Backend then adds a proposal summary built from the final `actions`. It
  names each Task or Meeting proposal and repeats each proposal's
  `clarificationQuestions[].question` word for word. The prose therefore cannot
  contradict the structured questions, and it cannot mention a proposal that was
  dropped by the payload whitelist.
- Any model sentence claiming that something was created, scheduled, sent, approved,
  added to a calendar, or saved is removed before the reply is returned.
- Email wording is shown only as a block labeled
  `**Suggested email text (unsaved - not created as a Gmail/Outlook draft and not sent):**`.
  Email is never an action.
- Attachments without `extractedText`, `text`, `transcription`, `transcript`, or
  `content` are named as "not read". `downloadUrl` is still never fetched.
- If a message has no text and no readable attachment text, the AI Backend returns an
  honest "I have not read this file" reply without calling the model.
- The replying agent is chosen from the synchronized catalog: an ACTIVE, non-stale
  `CHIEF_OF_STAFF` agent first, then `OPERATIONS`, then any other ACTIVE agent (lowest
  id wins ties). A disabled or stale agent is never chosen.
- The model is told that user-message context carries no organization Tasks,
  Meetings, calendar, CRM, sales, or finance data unless `context.facts` is supplied.
  It must say which data is unavailable instead of estimating.

### How a briefing is built

1. **Grounded draft (deterministic, no model).** Every required section for the
   briefing type is produced in the contract's order. Items and numbers come only
   from supplied facts, and each one lists the fact IDs it came from:
   - Decision cards come only from `actionProposals` facts. Their `proposalId` is the
     fact's `sourceId`.
   - A category that is `UNAVAILABLE` or omitted produces an `UNAVAILABLE` section.
     It is never turned into zero.
   - `PARTIAL` sections carry a fixed "Partial data (...): covers only the supplied
     records, not the whole organization." sentence.
2. **Narrative (model, optional).** The model may rewrite the overall summary and
   section summaries, and it may add recommendation-only items. The AI Backend drops
   any contribution that:
   - cites a fact that was not supplied, or a fact outside that section's categories;
   - contains a number that appears in neither the draft nor the facts;
   - claims that something was executed.

   The partial-data caveat is added back to rewritten `PARTIAL` summaries.
3. **Self-check.** `validate_briefing` checks the final response against the request.
   It checks section order, availability, every reference, every `proposalId`, and the
   `sourceRefs` table. A failure is a bug in the AI Backend, and the route returns
   `422` rather than a bad briefing.

### Remaining limitations

- **Idempotency storage.** analyze-source idempotency still uses the existing local
  JSON cache, and the agent catalog is still a local JSON file. Both have the same
  single-instance limitation as before. Briefing idempotency can use Redis; see §2.4.
- **Chat and organization data.** Chat can use organization data only if Main Backend
  sends `context.facts`, which it does not do today. Until then, questions such as "How
  is our pipeline?" get an explicit "that data was not supplied" answer.
- **Model-dependent guarantees.** Whether the model's own prose answers questions
  about unavailable data honestly depends on the model following the prompt. Tests
  check that the right context and instructions are sent. The service itself enforces
  the execution-claim filter, the structured questions, and `riskLevel`/`healthScore`.
- **Fact field names.** Briefing facts are read by field name (§3.3). A field that
  Main Backend names differently is ignored, not guessed.
- **No trend comparison.** `direction` is always `UNKNOWN` and `trajectory` defaults
  to `UNKNOWN`. There are no prior-period facts to compare against. The model can set
  `trajectory` only when it cites supplied facts.
- **`runId`.** `assistantMessage.runId` is not returned. It is optional in the
  contract.

---

## 2. Main Backend → AI Backend endpoints

Every call uses:

```http
x-ai-actions-secret: <AI_SERVICE_SHARED_SECRET>
Content-Type: application/json
```

All responses are raw JSON (no `{ success, data }` wrapper). Error bodies are
`{ "detail": "..." }`, or `{ "detail": [ { "type", "loc", "msg", "input" } ] }` for
validation errors.

### 2.1 `POST /api/v1/ai/jobs/analyze-source` (extended)

**Request:** unchanged from `ai_backend_impmentation_based_on_request.md` §4.1. One
optional addition: `context.facts`. When sent, it is an object keyed by fact category
(the same 15 category names as in §2.4), and each value is `{ availability, items[] }`.
It is not sent today, and the route works without it.

**Response:** unchanged fields plus `assistantMessage`:

| Field | Presence | Rule |
| --- | --- | --- |
| `assistantMessage` | Only when `source.type = USER_MESSAGE`; omitted (never `null`) otherwise | Object |
| `assistantMessage.responseId` | Required | `"{jobId}:reply:v1"`, or `"reply-{sha256(jobId)}:v1"` if that would exceed 200 chars. The same on every retry. |
| `assistantMessage.content` | Required | Markdown/plain text, 1..20,000 chars, never blank |
| `assistantMessage.agent` | Required | `{ id, name, type }` of an ACTIVE, non-stale synchronized catalog agent |
| `assistantMessage.runId` | Not returned | Optional in the contract; not implemented |
| `analysis.customerIntelligence.riskLevel` | Required | Now `UNKNOWN`, `LOW`, `MEDIUM`, `HIGH`, or `CRITICAL`. `UNKNOWN` always comes with `healthScore: 50`, which is a neutral placeholder, not a finding. |

`actions` rules are unchanged: only `CREATE_TASK` / `SCHEDULE_MEETING`, the same IDs,
payload whitelist, and question IDs. Assistant text never creates an executable action.

**Status codes (unchanged, plus one new cause of 502):**

| Status | Meaning | Main Backend should |
| --- | --- | --- |
| 200 | Valid response | Persist |
| 401 | Secret missing, or not configured on the AI Backend | Fix configuration (permanent) |
| 403 | Secret mismatch (existing behavior, kept) | Fix configuration (permanent) |
| 422 | Request body invalid | Permanent |
| 502 | Model call failed, or returned no analysis. **New:** also returned for a USER_MESSAGE when the model wrote no reply and there are no actions. | Retry |
| 503 | Agent catalog unsynchronized, or has no ACTIVE agent | Retry |
| 500 | Unexpected error | Retry |

**Retries and idempotency:** unchanged. The first `200` for
`organizationId + (idempotencyKey or jobId)` is replayed byte-for-byte for 7 days,
including `assistantMessage.responseId`. Errors are not cached.

**Latency (measured, not a guarantee):** these are live OpenAI calls (model
`gpt-5.6-luna`) through the real analyzer, using the synthetic chat fixtures in this
document:

- actionable message: 8.55 s, 4.79 s, 4.49 s;
- non-actionable message: 2.88 s, 3.38 s.

All five were under the 30-second Main Backend timeout. Long meeting transcripts were
**not** measured and may be slower. After a Main Backend timeout, the AI Backend keeps
working and caches the result, so the next retry normally replays it. Whether the
in-flight request survives a client disconnect has not been verified on the deployed
host.

### 2.2 `POST /api/v1/ai/actions/refine` (unchanged)

The request, response, and status codes are exactly as in
`ai_backend_impmentation_based_on_request.md` §5. §4.3 below shows a chat-created
meeting refined with only its start time: `actionId`, `actionType`,
`proposedByAgent`, and the unanswered Hassan email question are all preserved.

### 2.3 `POST /api/v1/ai/agents/events` (unchanged)

As in `ai_backend_impmentation_based_on_request.md` §6.

### 2.4 `POST /api/v1/ai/briefings/generate` (new)

Call this route from a background job, never from a user request path.

**Request fields**

| Field | Required | Rule |
| --- | --- | --- |
| `schemaVersion` | yes | Exactly `"1.0"` |
| `jobId` | yes | 1..200 chars; echoed in the response |
| `idempotencyKey` | recommended | 1..300 chars; `jobId` is used if absent |
| `organizationId` | yes | 1..200 chars |
| `briefingType` | yes | `TODAY`, `TEAM_CHALLENGES`, or `WEEKLY_REVIEW` |
| `period.start`, `period.end` | yes | ISO-8601 with `Z` or an explicit offset. `start < end`. The period is `[start, end)`. |
| `period.timezone` | yes | Valid IANA name. Local times in item `detail` text use it. |
| `requester.userId` | yes | 1..200 chars |
| `requester.scopeHash` | yes | 1..200 chars. Identifies the permission scope of the facts. |
| `requester.name`, `requester.language` | no | |
| `organization` | no | `{ name?, industry?, ... }` |
| `agents` | no | Catalog snapshot, at most 500 items. Informational only; never treated as runtime health. |
| `facts` | no | Object with **only** these keys: `tasks`, `meetings`, `actionProposals`, `sourceAnalyses`, `agentActivity`, `sales`, `customers`, `support`, `finance`, `vendors`, `marketing`, `productDesign`, `roi`, `aiQuality`, `strategicNotes`. An omitted key means `UNAVAILABLE`. An unknown key is a `400`. |
| `facts.<category>.availability` | yes | `AVAILABLE`, `PARTIAL`, or `UNAVAILABLE`. `UNAVAILABLE` must have `items: []`. |
| `facts.<category>.items[]` | | At most 2,000 per category. Fact `id`s must be unique across **all** categories. |
| `items[].id` | yes | 1..200 chars. Referenced by `sourceRefs`. |
| `items[].sourceType`, `items[].sourceId` | yes | 1..64 and 1..200 chars. For `actionProposals`, `sourceId` **must be the real Main Backend proposal `_id`**, because it becomes the executable `proposalId`. |
| `items[].capturedAt` | yes | ISO-8601 with `Z` or an offset; echoed exactly |
| `items[].data` | no | Object; see §3.3 for the fields that are read |
| `generatedAt` | no | Not part of idempotency |

**Response fields**

| Field | Rule |
| --- | --- |
| `jobId`, `briefingType` | Echo the request |
| `period` | The request's `period`, echoed exactly |
| `summary` | 1..4,000 chars |
| `trajectory` | `POSITIVE`, `NEUTRAL`, `NEGATIVE`, or `UNKNOWN` |
| `headlineMetrics[]` | `{ key, label, value, unit, direction, severity, sourceRefs[≥1] }`. Only from `AVAILABLE` categories, and only non-zero counts. A zero has no fact to reference, so the section summary states it instead. |
| `sections[]` | Every required ID, in this order (see below), each `{ id, title, kind, availability, summary, items[] }` |
| `sections[].items[]` | `{ id, label, detail?, status?, severity?, value?+unit?, sourceRefs[≥1], recommendationOnly, proposalId?, proposalAction? }` |
| `sourceRefs[]` | `{ ref, sourceType, sourceId, capturedAt }` for every fact referenced anywhere, copied from the request |
| `confidence` | 0..1, based on coverage: `0.4 + 0.5 × (AVAILABLE + 0.5 × PARTIAL sections) / section count` |

Required section order:

- `TODAY`: `primary_focus, overnight_movements, ceo_action_items, pipeline_revenue, client_health, operational_status, financial_pulse, vendor_accountability, marketing_growth, design_status, ceo_notes`
- `TEAM_CHALLENGES`: `completed_milestones, ceo_action_items, next_day_decisions, key_risks, strategic_blockers, financial_movements, operational_metrics, vendor_performance, priority_alignment, team_accountability, escalations, ceo_notes`
- `WEEKLY_REVIEW`: `executive_summary, roi_efficiency, sales_revenue, client_health, delivery_milestones, marketing_growth, product_creative, ai_system_health, financial_movements, vendor_performance, strategic_shift, ceo_notes`

**Section availability.** A section is `AVAILABLE` only if all of its categories are
`AVAILABLE`, and `UNAVAILABLE` only if all of them are `UNAVAILABLE`. Any mix is
`PARTIAL`. For example, `client_health` uses `customers` and `sourceAnalyses`. With
customers unavailable and one call analysis supplied, it is `PARTIAL` and shows the
call only as a "Source-level signal ... not a customer-wide trend".

**Decision cards (approval boundary)**

| Proposal fact `data.status` | Card | `recommendationOnly` | `proposalId` | `proposalAction` |
| --- | --- | --- | --- | --- |
| `PENDING` | "Approve: ..." | `false` | fact `sourceId` | `APPROVE` |
| `FAILED` | "Retry: ..." | `false` | fact `sourceId` | `RETRY` |
| `NEEDS_CLARIFICATION` | "Answer open questions: ..." | `true` | fact `sourceId` (for linking only) | absent |
| anything else | not a decision card | | | |

A `recommendationOnly: true` item never carries `proposalAction`. The AI Backend never
approves, rejects, retries, or executes anything.

**Status codes and retries**

| Status | When | Main Backend should |
| --- | --- | --- |
| 200 | Briefing generated, or replayed for the same key and input | Store it |
| 400 | Invalid JSON; bad schema, period, timezone, type, or fact; unknown fact category; `UNAVAILABLE` with items; duplicate fact id | Permanent. Fix the request. |
| 401 | Secret missing or wrong (**401 for both**, unlike analyze-source) | Permanent until configuration is fixed |
| 409 | Same `organizationId + idempotencyKey` with different canonical input | Permanent. This is a key-construction bug. |
| 422 | The AI Backend could not produce a contract-valid briefing (a bug on the AI side) | Permanent. Report it. |
| 429 | Model provider rate-limited | Retry with backoff, same key and body |
| 503 | Model unavailable or failed, or the same key is still being generated by another attempt after waiting 20 s | Retry with backoff, same key and body |
| 500 | Unexpected | Retry |

A missing finance, CRM, vendor, support, or other domain is **not** an error. It
returns `200` with `UNAVAILABLE` sections.

**Canonical input for idempotency:**

```text
sha256(sorted-key JSON of: schemaVersion, jobId, organizationId, briefingType, period,
requester.userId, requester.scopeHash, requester.language, organization, agents,
all 15 fact categories {availability, items} with omitted categories normalized to UNAVAILABLE)
```

`generatedAt` is excluded, so a retry with a new `generatedAt` replays instead of
returning `409`. Any change to a fact, an availability value, the period, or the
scope with the same key returns `409`.

**Idempotency storage.** Set with `BRIEFING_IDEMPOTENCY_BACKEND`:

- `file` (default) is correct for **one** AI Backend instance.
- `redis` is required whenever more than one replica can receive requests. Set
  `BRIEFING_IDEMPOTENCY_REDIS_URL` to a Redis instance shared by every replica, and
  install the optional extra with `uv sync --extra redis`.

The Redis backend claims a key atomically with `SET NX EX` (in-flight claim expires
after 600 s). Finished briefings are kept for 30 days.

**Model settings.** `BRIEFING_NARRATIVE_LLM_ENABLED=false` produces the deterministic,
grounded narrative with no model call. The `TEAM_CHALLENGES`, `WEEKLY_REVIEW`, and
unavailable-data examples below use that mode. With the default `true`, a missing or
failing OpenAI configuration returns `503`.

**Measured latency:** 8.13 s and 8.48 s for the full `TODAY` fixture, using live
OpenAI and the narrative stage. Use a background-job timeout of at least 60 s.

---

## 3. Work still required in Main Backend

### 3.1 Chat replies (`assistantMessage`)

1. In the analyze-source result handler, accept the optional `assistantMessage` and
   validate it:
   - it is present only when `source.type` is `USER_MESSAGE`;
   - `responseId` is at most 200 chars;
   - `content` is 1..20,000 chars;
   - `agent.id` exists in your agent catalog.

   Treat an invalid `assistantMessage` like any other invalid success body.
2. Persist it with `MessagesRepository.createAi()` **idempotently by `responseId`**,
   for example with a unique index on `(organizationId, responseId)`. A queue retry
   returns the same `responseId` and must not create a second message. Link it to the
   conversation and the source message, and store the agent snapshot.
3. Persist `actions` as proposals exactly as today. Show proposal cards **only from
   stored proposals**; never parse `content` into an action.
4. Render `content` as Markdown. It can contain a labeled, unsaved email suggestion.
   Do not offer "send" or "save draft" for it.
5. Tolerate a missing `assistantMessage` on `USER_MESSAGE`. A response cached before
   this deployment (retention 7 days) replays without one.
6. Optional: send `context.facts` with permission-checked facts, in the same shape as
   briefing facts, so the chat can answer organization questions.

### 3.2 Briefings: job, storage, and serving

1. Add a background job per `(organization, requester scope, briefingType, period)`.
   Compute `period` in the requester's or organization's timezone as `[start, end)`,
   with offset-aware instants.
2. Build `idempotencyKey` from the job identity plus a hash of the fact set, as in the
   contract. Retry `429`/`5xx` with the **same key and the same body**. Treat `409` as
   a bug.
3. Store the raw response. Serve it to the frontend only to users whose permission
   scope matches the `scopeHash` it was generated for.
4. Render sections in the returned order. Show `UNAVAILABLE` sections as "data not
   available", never as zero. Show a `PARTIAL` badge.

### 3.3 Collecting authorized facts

Main Backend owns authorization, organization isolation, and availability
classification. Mark a category:

- `AVAILABLE` only when the full set for the scope is included; an empty list then
  means a real zero;
- `PARTIAL` when only some records are included;
- `UNAVAILABLE` when the source does not exist yet.

Fact `data` fields the AI Backend reads (other fields are passed to the narrative
model as context but never become numbers):

| Category | Fields read |
| --- | --- |
| `tasks` | `title`, `status` (`TODO`/`IN_PROGRESS`/`BLOCKED`/`ON_HOLD`/`DONE`/`COMPLETED`/`CANCELLED`...), `priority` (`LOW`/`MEDIUM`/`HIGH`/`CRITICAL`/`URGENT`), `dueDate`, `completedAt`, `updatedAt`, `assigneeName` (or `assignedToName`, `ownerName`, `assignee.name`), `blocked`, `blockedReason` |
| `meetings` | `title`, `status`, `startsAt`, `endedAt`, `updatedAt` |
| `actionProposals` | `title` (or `payload.title`), `actionType`, `status` (`PENDING`/`NEEDS_CLARIFICATION`/`FAILED`/`EXECUTED`/`APPROVED`/`REJECTED`), `clarificationQuestions[].question`, `error`, `updatedAt`, `executedAt`, `priority`. **`sourceId` = proposal `_id`.** |
| `sourceAnalyses` | `title`, `sourceType` (`GOOGLE_MEET`, `CALL_TRANSCRIPT`, ...), `summary`, `riskLevel` (or `customerIntelligence.riskLevel`), `analyzedAt` |
| all other categories | `title`/`name`/`label`, `summary`/`description`/`detail`/`note`/`text`, `status`, `severity`/`priority`/`riskLevel`, `value` + `unit` (one of `COUNT`, `PERCENT`, `CURRENCY_USD`, `MINUTES`, `HOURS`, `SCORE`, `TEXT`), or `amount` + `currency: "USD"` |
| `strategicNotes` | also `kind`: `STRATEGIC_SHIFT`/`STRATEGY`/`PIVOT` feeds `strategic_shift`; `BLOCKER` feeds `strategic_blockers` |

Additional conventions:

- **Derived aggregates.** Use `sourceType: "DERIVED_AGGREGATE"` with `value`, `unit`,
  and a `derivation` sentence. The derivation is shown as the item detail.
- **Platform billing.** Mark platform billing facts with `sourceType`
  `PLATFORM_SUBSCRIPTION` (or `data.scope: "PLATFORM"`). They are excluded from every
  revenue section.
- **Timestamps.** All timestamps must carry `Z` or an offset. A time without one is
  ignored.

### 3.4 Approval boundary

- Show Approve or Retry controls only for items with `recommendationOnly: false`.
  They must call the existing
  `POST /api/v1/ai-actions/proposals/{proposalId}/approve` or `/retry` routes with the
  user's own authorization, after re-checking the proposal's current status. A
  briefing is a snapshot and may be stale.
- Items with `recommendationOnly: true` may link to the proposal, but they never
  trigger a command.
- Main Backend remains the only service that approves or executes anything.

### 3.5 Deployment

If more than one AI Backend replica can receive traffic:

- configure `BRIEFING_IDEMPOTENCY_BACKEND=redis`;
- also plan a shared store for the pre-existing analyze-source cache and agent catalog.

Both of those are still local files.

---

## 4. Examples from working test fixtures

Every example below was produced by sending the request through the real FastAPI route
with `scripts/render_handoff_examples.py`. That script uses:

- the synthetic catalog agent above;
- a **scripted** model turn from `tests/cos_fixtures.py`, standing in for OpenAI;
- a temporary idempotency store.

The same fixtures are asserted in `tests/test_chief_of_staff_chat.py` and
`tests/test_executive_briefings.py`. With a live model, the wording of the
model-written sentences differs. The structure, IDs, questions, references, and
availability do not.

### 4.1 Normal chat message: `assistantMessage`, `actions: []`, full `analysis`

The question needs CRM data that is not in the request. The scripted model returned
`customer_health_score: 72` with `UNKNOWN` risk; the AI Backend returns the neutral 50.

Request:

```json
{
  "schemaVersion": "1.0",
  "jobId": "source-user_message-66cc9bdfa847ea856c7b41d6",
  "idempotencyKey": "source-user_message-66cc9bdfa847ea856c7b41d6",
  "organizationId": "66cc9bdfa847ea856c7b41b0",
  "source": {
    "type": "USER_MESSAGE",
    "id": "66cc9bdfa847ea856c7b41d6"
  },
  "context": {
    "organizationId": "66cc9bdfa847ea856c7b41b0",
    "source": {
      "type": "USER_MESSAGE",
      "id": "66cc9bdfa847ea856c7b41d6"
    },
    "occurredAt": "2026-09-18T06:00:00.000Z",
    "organization": {
      "organizationId": "66cc9bdfa847ea856c7b41b0",
      "name": "Example Ltd.",
      "timezone": "Asia/Dhaka"
    },
    "requester": {
      "userId": "66cc9bdfa847ea856c7b41d5",
      "name": "Rifat Hossain",
      "timezone": "Asia/Dhaka"
    },
    "effectiveTimezone": "Asia/Dhaka",
    "conversationId": "66cc9bdfa847ea856c7b41c0",
    "latestMessageId": "66cc9bdfa847ea856c7b41d6",
    "message": {
      "id": "66cc9bdfa847ea856c7b41d6",
      "senderType": "USER",
      "senderId": "66cc9bdfa847ea856c7b41d5",
      "type": "TEXT",
      "content": "Thanks! How is our sales pipeline looking this week?",
      "processingStatus": "PENDING",
      "createdAt": "2026-09-18T06:00:00.000Z"
    },
    "conversation": {
      "id": "66cc9bdfa847ea856c7b41c0",
      "title": "New Chat",
      "totalMessageCount": 1,
      "history": []
    },
    "attachments": [],
    "pendingProposals": []
  },
  "generatedAt": "2026-09-18T06:00:00.000Z"
}
```

Response `200`:

```json
{
  "requestId": "source-user_message-66cc9bdfa847ea856c7b41d6",
  "source": {
    "type": "USER_MESSAGE",
    "id": "66cc9bdfa847ea856c7b41d6"
  },
  "assistantMessage": {
    "responseId": "source-user_message-66cc9bdfa847ea856c7b41d6:reply:v1",
    "content": "I can't report on your sales pipeline yet: no CRM or sales records were included with this message, so I don't have deal values, stages, or this week's movement. If you paste the figures or once pipeline data is shared with me, I can summarize it and flag deals that need attention.",
    "agent": {
      "id": "66cc9bdfa847ea856c7b41a1",
      "name": "Layla",
      "type": "CHIEF_OF_STAFF"
    }
  },
  "actions": [],
  "analysis": {
    "summary": "The user asked about the sales pipeline. No sales or CRM data was supplied with the message.",
    "overallConfidence": 0.9,
    "sentimentAnalysis": {
      "score": {
        "positive": 20.0,
        "neutral": 80.0,
        "negative": 0.0
      }
    },
    "customerIntelligence": {
      "healthScore": 50.0,
      "riskLevel": "UNKNOWN"
    },
    "patternDetection": {},
    "classifiedSegments": []
  }
}
```

### 4.2 Actionable chat message: reply plus `CREATE_TASK` and `SCHEDULE_MEETING`

Request:

```json
{
  "schemaVersion": "1.0",
  "jobId": "source-user_message-66cc9bdfa847ea856c7b41d4",
  "idempotencyKey": "source-user_message-66cc9bdfa847ea856c7b41d4",
  "organizationId": "66cc9bdfa847ea856c7b41b0",
  "source": {
    "type": "USER_MESSAGE",
    "id": "66cc9bdfa847ea856c7b41d4"
  },
  "context": {
    "organizationId": "66cc9bdfa847ea856c7b41b0",
    "source": {
      "type": "USER_MESSAGE",
      "id": "66cc9bdfa847ea856c7b41d4"
    },
    "occurredAt": "2026-09-18T06:00:00.000Z",
    "organization": {
      "organizationId": "66cc9bdfa847ea856c7b41b0",
      "name": "Example Ltd.",
      "timezone": "Asia/Dhaka"
    },
    "requester": {
      "userId": "66cc9bdfa847ea856c7b41d5",
      "name": "Rifat Hossain",
      "timezone": "Asia/Dhaka"
    },
    "effectiveTimezone": "Asia/Dhaka",
    "conversationId": "66cc9bdfa847ea856c7b41c0",
    "latestMessageId": "66cc9bdfa847ea856c7b41d4",
    "message": {
      "id": "66cc9bdfa847ea856c7b41d4",
      "senderType": "USER",
      "senderId": "66cc9bdfa847ea856c7b41d5",
      "type": "TEXT",
      "content": "Create a task to send the quotation, and arrange a Google Meet with Hassan tomorrow. I haven't chosen the meeting time, and I don't have his email.",
      "processingStatus": "PENDING",
      "createdAt": "2026-09-18T06:00:00.000Z"
    },
    "conversation": {
      "id": "66cc9bdfa847ea856c7b41c0",
      "title": "New Chat",
      "totalMessageCount": 1,
      "history": []
    },
    "attachments": [],
    "pendingProposals": []
  },
  "generatedAt": "2026-09-18T06:00:00.000Z"
}
```

Response `200`. No `startsAt` or invitee email is invented. The reply lists exactly the
two structured questions and states that nothing is created before approval.

```json
{
  "requestId": "source-user_message-66cc9bdfa847ea856c7b41d4",
  "source": {
    "type": "USER_MESSAGE",
    "id": "66cc9bdfa847ea856c7b41d4"
  },
  "assistantMessage": {
    "responseId": "source-user_message-66cc9bdfa847ea856c7b41d4:reply:v1",
    "content": "Happy to help with the quotation and the call with Hassan.\n\nI prepared 2 proposals for your review:\n- Task proposal: **Send the quotation**\n- Meeting proposal (Google Meet): **Google Meet with Hassan**\n  - Needs an answer: What time on September 19, 2026 should the meeting start?\n  - Needs an answer: What email address should be used to invite Hassan?\nPlease answer the open questions above so the affected proposal can be completed.\nNothing is created or scheduled until you approve each proposal.",
    "agent": {
      "id": "66cc9bdfa847ea856c7b41a1",
      "name": "Layla",
      "type": "CHIEF_OF_STAFF"
    }
  },
  "actions": [
    {
      "actionId": "task-001",
      "actionType": "CREATE_TASK",
      "proposedByAgent": {
        "id": "66cc9bdfa847ea856c7b41a1",
        "name": "Layla",
        "type": "CHIEF_OF_STAFF"
      },
      "payload": {
        "title": "Send the quotation",
        "priority": "MEDIUM"
      },
      "confidence": 0.91,
      "evidence": [
        {
          "text": "Create a task to send the quotation"
        }
      ],
      "clarificationQuestions": []
    },
    {
      "actionId": "meeting-001",
      "actionType": "SCHEDULE_MEETING",
      "proposedByAgent": {
        "id": "66cc9bdfa847ea856c7b41a1",
        "name": "Layla",
        "type": "CHIEF_OF_STAFF"
      },
      "payload": {
        "platform": "GOOGLE_MEET",
        "title": "Google Meet with Hassan",
        "durationMinutes": 30,
        "timezone": "Asia/Dhaka",
        "sendBot": true
      },
      "confidence": 0.86,
      "evidence": [
        {
          "text": "arrange a Google Meet with Hassan tomorrow"
        }
      ],
      "clarificationQuestions": [
        {
          "id": "meeting-start-time",
          "field": "startsAt",
          "question": "What time on September 19, 2026 should the meeting start?",
          "inputType": "datetime",
          "required": true
        },
        {
          "id": "invitee-email-hassan",
          "field": "invitees",
          "question": "What email address should be used to invite Hassan?",
          "inputType": "email",
          "required": true
        }
      ]
    }
  ],
  "analysis": {
    "summary": "The user requested a quotation task and a Google Meet with Hassan. The meeting time and Hassan's email are missing.",
    "overallConfidence": 0.885,
    "sentimentAnalysis": {
      "score": {
        "positive": 0.0,
        "neutral": 100.0,
        "negative": 0.0
      }
    },
    "customerIntelligence": {
      "healthScore": 50.0,
      "riskLevel": "UNKNOWN"
    },
    "patternDetection": {},
    "classifiedSegments": [
      {
        "id": "segment-001",
        "category": "ACTION_ITEM",
        "text": "Create a task to send the quotation",
        "confidence": 0.91
      },
      {
        "id": "segment-002",
        "category": "ACTION_ITEM",
        "text": "arrange a Google Meet with Hassan tomorrow",
        "confidence": 0.86
      }
    ]
  }
}
```

### 4.3 Clarification: answer only the start time

Request to `POST /api/v1/ai/actions/refine`:

```json
{
  "requestId": "source-user_message-66cc9bdfa847ea856c7b41d4",
  "proposal": {
    "id": "66ee9bdfa847ea856c7b41d3",
    "schemaVersion": "1.0",
    "proposalId": "source-user_message-66cc9bdfa847ea856c7b41d4:meeting-001",
    "requestId": "source-user_message-66cc9bdfa847ea856c7b41d4",
    "actionType": "SCHEDULE_MEETING",
    "proposedByAgent": {
      "id": "66cc9bdfa847ea856c7b41a1",
      "name": "Layla",
      "type": "CHIEF_OF_STAFF"
    },
    "source": {
      "type": "USER_MESSAGE",
      "id": "66cc9bdfa847ea856c7b41d4"
    },
    "payload": {
      "platform": "GOOGLE_MEET",
      "title": "Google Meet with Hassan",
      "durationMinutes": 30,
      "timezone": "Asia/Dhaka",
      "sendBot": true
    },
    "evidence": [
      {
        "text": "arrange a Google Meet with Hassan tomorrow"
      }
    ],
    "clarificationQuestions": [
      {
        "id": "meeting-start-time",
        "field": "startsAt",
        "question": "What time on September 19, 2026 should the meeting start?",
        "inputType": "datetime",
        "required": true
      },
      {
        "id": "invitee-email-hassan",
        "field": "invitees",
        "question": "What email address should be used to invite Hassan?",
        "inputType": "email",
        "required": true
      }
    ],
    "clarificationAnswers": {
      "meeting-start-time": "2026-09-19T15:00:00+06:00"
    },
    "revision": 1,
    "status": "ANALYZING"
  },
  "clarification": {
    "questionId": "meeting-start-time",
    "answer": "2026-09-19T15:00:00+06:00"
  }
}
```

Response `200`. The identity and agent snapshot are preserved, the payload is complete,
and the unanswered email question remains.

```json
{
  "action": {
    "actionId": "meeting-001",
    "actionType": "SCHEDULE_MEETING",
    "proposedByAgent": {
      "id": "66cc9bdfa847ea856c7b41a1",
      "name": "Layla",
      "type": "CHIEF_OF_STAFF"
    },
    "payload": {
      "platform": "GOOGLE_MEET",
      "title": "Google Meet with Hassan",
      "durationMinutes": 30,
      "timezone": "Asia/Dhaka",
      "sendBot": true,
      "startsAt": "2026-09-19T09:00:00.000Z"
    },
    "confidence": 0.6,
    "evidence": [
      {
        "text": "arrange a Google Meet with Hassan tomorrow"
      }
    ],
    "clarificationQuestions": [
      {
        "id": "invitee-email-hassan",
        "field": "invitees",
        "question": "What email address should be used to invite Hassan?",
        "inputType": "email",
        "required": true
      }
    ]
  }
}
```

### 4.4 Briefing request with every fact category, and the `TODAY` response

Request:

```json
{
  "schemaVersion": "1.0",
  "jobId": "briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-today-2026-09-17",
  "idempotencyKey": "briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-today-2026-09-17",
  "organizationId": "66cc9bdfa847ea856c7b41b0",
  "briefingType": "TODAY",
  "period": {
    "start": "2026-09-17T18:00:00.000Z",
    "end": "2026-09-18T18:00:00.000Z",
    "timezone": "Asia/Dhaka"
  },
  "requester": {
    "userId": "66cc9bdfa847ea856c7b41d5",
    "name": "Rifat Hossain",
    "language": "en",
    "scopeHash": "scope-owner-all"
  },
  "organization": {
    "name": "Example Ltd.",
    "industry": "Software"
  },
  "agents": [
    {
      "id": "66cc9bdfa847ea856c7b41a1",
      "name": "Layla",
      "type": "CHIEF_OF_STAFF",
      "status": "ACTIVE"
    }
  ],
  "facts": {
    "tasks": {
      "availability": "AVAILABLE",
      "items": [
        {
          "id": "task-fact-1",
          "sourceType": "TASK",
          "sourceId": "66dd9bdfa847ea856c7b4101",
          "capturedAt": "2026-09-18T05:30:00.000Z",
          "data": {
            "title": "Review quotation for Acme",
            "status": "TODO",
            "priority": "HIGH",
            "dueDate": "2026-09-18T11:00:00.000Z",
            "assigneeName": "Rifat Hossain"
          }
        },
        {
          "id": "task-fact-2",
          "sourceType": "TASK",
          "sourceId": "66dd9bdfa847ea856c7b4102",
          "capturedAt": "2026-09-18T05:30:00.000Z",
          "data": {
            "title": "Prepare vendor contract renewal",
            "status": "IN_PROGRESS",
            "priority": "MEDIUM",
            "dueDate": "2026-09-16T12:00:00.000Z",
            "assigneeName": "Nadia Rahman"
          }
        },
        {
          "id": "task-fact-3",
          "sourceType": "TASK",
          "sourceId": "66dd9bdfa847ea856c7b4103",
          "capturedAt": "2026-09-18T05:30:00.000Z",
          "data": {
            "title": "Publish September newsletter",
            "status": "DONE",
            "priority": "LOW",
            "dueDate": "2026-09-17T12:00:00.000Z",
            "completedAt": "2026-09-17T20:15:00.000Z",
            "assigneeName": "Nadia Rahman"
          }
        },
        {
          "id": "task-fact-4",
          "sourceType": "TASK",
          "sourceId": "66dd9bdfa847ea856c7b4104",
          "capturedAt": "2026-09-18T05:30:00.000Z",
          "data": {
            "title": "Draft Q4 hiring plan",
            "status": "BLOCKED",
            "priority": "HIGH",
            "dueDate": "2026-09-19T10:00:00.000Z",
            "blockedReason": "Waiting for budget approval",
            "assigneeName": "Rifat Hossain"
          }
        }
      ]
    },
    "meetings": {
      "availability": "AVAILABLE",
      "items": [
        {
          "id": "meeting-fact-1",
          "sourceType": "MEETING",
          "sourceId": "66dd9bdfa847ea856c7b4201",
          "capturedAt": "2026-09-18T05:30:00.000Z",
          "data": {
            "title": "Weekly sync with Acme",
            "status": "SCHEDULED",
            "platform": "GOOGLE_MEET",
            "startsAt": "2026-09-18T08:00:00.000Z",
            "durationMinutes": 30
          }
        }
      ]
    },
    "actionProposals": {
      "availability": "AVAILABLE",
      "items": [
        {
          "id": "proposal-fact-1",
          "sourceType": "AI_ACTION_PROPOSAL",
          "sourceId": "66ee9bdfa847ea856c7b41d2",
          "capturedAt": "2026-09-18T05:45:00.000Z",
          "data": {
            "title": "Project meeting with Hassan",
            "actionType": "SCHEDULE_MEETING",
            "status": "PENDING",
            "updatedAt": "2026-09-18T04:00:00.000Z"
          }
        },
        {
          "id": "proposal-fact-2",
          "sourceType": "AI_ACTION_PROPOSAL",
          "sourceId": "66ee9bdfa847ea856c7b41d3",
          "capturedAt": "2026-09-18T05:45:00.000Z",
          "data": {
            "title": "Google Meet with Hassan",
            "actionType": "SCHEDULE_MEETING",
            "status": "NEEDS_CLARIFICATION",
            "clarificationQuestions": [
              {
                "id": "invitee-email-hassan",
                "question": "What email address should be used to invite Hassan?"
              }
            ]
          }
        },
        {
          "id": "proposal-fact-3",
          "sourceType": "AI_ACTION_PROPOSAL",
          "sourceId": "66ee9bdfa847ea856c7b41d5",
          "capturedAt": "2026-09-18T05:45:00.000Z",
          "data": {
            "title": "Send the quotation",
            "actionType": "CREATE_TASK",
            "status": "FAILED",
            "error": "The assignee is no longer a member of this organization.",
            "updatedAt": "2026-09-17T22:10:00.000Z"
          }
        },
        {
          "id": "proposal-fact-4",
          "sourceType": "AI_ACTION_PROPOSAL",
          "sourceId": "66ee9bdfa847ea856c7b41d6",
          "capturedAt": "2026-09-18T05:45:00.000Z",
          "data": {
            "title": "Kickoff call with Acme",
            "actionType": "SCHEDULE_MEETING",
            "status": "EXECUTED",
            "executedAt": "2026-09-16T09:30:00.000Z"
          }
        }
      ]
    },
    "sourceAnalyses": {
      "availability": "PARTIAL",
      "items": [
        {
          "id": "analysis-fact-1",
          "sourceType": "SOURCE_ANALYSIS",
          "sourceId": "6aa8cd0bfbd336c941c82f89",
          "capturedAt": "2026-09-17T19:05:00.000Z",
          "data": {
            "title": "Google Meet with Acme",
            "sourceType": "GOOGLE_MEET",
            "summary": "Acme raised pricing concerns about the renewal.",
            "riskLevel": "HIGH",
            "healthScore": 42,
            "analyzedAt": "2026-09-17T19:00:00.000Z"
          }
        }
      ]
    },
    "agentActivity": {
      "availability": "UNAVAILABLE",
      "items": []
    },
    "sales": {
      "availability": "AVAILABLE",
      "items": [
        {
          "id": "sales-fact-1",
          "sourceType": "DERIVED_AGGREGATE",
          "sourceId": "agg-open-pipeline-2026-09-18",
          "capturedAt": "2026-09-18T05:00:00.000Z",
          "data": {
            "title": "Open pipeline value",
            "metricKey": "open_pipeline_value",
            "value": 48000,
            "unit": "CURRENCY_USD",
            "derivation": "Sum of the amount of 6 open CRM opportunities (sales-opportunity records) at 2026-09-18T05:00Z."
          }
        },
        {
          "id": "sales-fact-2",
          "sourceType": "PLATFORM_SUBSCRIPTION",
          "sourceId": "sub-66cc9bdfa847ea856c7b41b0",
          "capturedAt": "2026-09-18T05:00:00.000Z",
          "data": {
            "title": "Noltra subscription MRR",
            "value": 99,
            "unit": "CURRENCY_USD",
            "scope": "PLATFORM"
          }
        }
      ]
    },
    "customers": {
      "availability": "UNAVAILABLE",
      "items": []
    },
    "support": {
      "availability": "UNAVAILABLE",
      "items": []
    },
    "finance": {
      "availability": "UNAVAILABLE",
      "items": []
    },
    "vendors": {
      "availability": "UNAVAILABLE",
      "items": []
    },
    "marketing": {
      "availability": "PARTIAL",
      "items": [
        {
          "id": "marketing-fact-1",
          "sourceType": "MARKETING_METRIC",
          "sourceId": "66dd9bdfa847ea856c7b4301",
          "capturedAt": "2026-09-18T05:00:00.000Z",
          "data": {
            "title": "September newsletter open rate",
            "value": 38.5,
            "unit": "PERCENT",
            "campaign": "September newsletter"
          }
        }
      ]
    },
    "productDesign": {
      "availability": "PARTIAL",
      "items": [
        {
          "id": "design-fact-1",
          "sourceType": "DESIGN_ITEM",
          "sourceId": "66dd9bdfa847ea856c7b4401",
          "capturedAt": "2026-09-18T05:00:00.000Z",
          "data": {
            "title": "Pricing page redesign",
            "status": "IN_REVIEW",
            "description": "Awaiting CEO feedback on the second draft."
          }
        }
      ]
    },
    "roi": {
      "availability": "UNAVAILABLE",
      "items": []
    },
    "aiQuality": {
      "availability": "UNAVAILABLE",
      "items": []
    },
    "strategicNotes": {
      "availability": "AVAILABLE",
      "items": [
        {
          "id": "note-fact-1",
          "sourceType": "STRATEGIC_NOTE",
          "sourceId": "66dd9bdfa847ea856c7b4501",
          "capturedAt": "2026-09-18T05:00:00.000Z",
          "data": {
            "title": "Prioritize the Acme renewal",
            "kind": "STRATEGIC_SHIFT",
            "text": "Focus the team on retaining Acme before starting new outreach."
          }
        }
      ]
    }
  },
  "generatedAt": "2026-09-18T06:00:00.000Z"
}
```

Response `200`, with a scripted narrative (`BRIEFING_NARRATIVE_LLM_ENABLED=true`). It
contains all 11 sections: `AVAILABLE`, `PARTIAL`, and `UNAVAILABLE`.

The scripted model also proposed a `financial_pulse` recommendation citing an invented
fact, `finance-fact-invented` ("Cash runway is 14 months"). It was dropped. The
platform subscription fact `sales-fact-2` does not appear in `pipeline_revenue`.

```json
{
  "jobId": "briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-today-2026-09-17",
  "briefingType": "TODAY",
  "period": {
    "start": "2026-09-17T18:00:00.000Z",
    "end": "2026-09-18T18:00:00.000Z",
    "timezone": "Asia/Dhaka"
  },
  "summary": "Today centers on the Acme quotation due at 17:00 Dhaka time and one overdue vendor contract task. One meeting proposal awaits your approval and one failed task proposal needs a retry or rejection. Finance, vendor, customer, and support data were not supplied.",
  "trajectory": "UNKNOWN",
  "headlineMetrics": [
    {
      "key": "tasks_due_today",
      "label": "Tasks due today",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "MEDIUM",
      "sourceRefs": [
        "task-fact-1"
      ]
    },
    {
      "key": "overdue_tasks",
      "label": "Overdue tasks",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "HIGH",
      "sourceRefs": [
        "task-fact-2"
      ]
    },
    {
      "key": "meetings_today",
      "label": "Meetings today",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "INFO",
      "sourceRefs": [
        "meeting-fact-1"
      ]
    },
    {
      "key": "pending_approvals",
      "label": "Proposals awaiting approval",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "MEDIUM",
      "sourceRefs": [
        "proposal-fact-1"
      ]
    }
  ],
  "sections": [
    {
      "id": "primary_focus",
      "title": "Today's Primary Focus",
      "kind": "LIST",
      "availability": "AVAILABLE",
      "summary": "Finish the Acme quotation review before it is due, then unblock the overdue vendor contract renewal.",
      "items": [
        {
          "id": "primary_focus-task-fact-1",
          "label": "Review quotation for Acme",
          "detail": "Due 2026-09-18 17:00 (Asia/Dhaka)",
          "status": "DUE_IN_PERIOD",
          "severity": "HIGH",
          "sourceRefs": [
            "task-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "primary_focus-task-fact-2",
          "label": "Prepare vendor contract renewal",
          "detail": "Overdue: was due 2026-09-16 18:00 (Asia/Dhaka)",
          "status": "OVERDUE",
          "severity": "HIGH",
          "sourceRefs": [
            "task-fact-2"
          ],
          "recommendationOnly": true
        },
        {
          "id": "primary_focus-task-fact-4",
          "label": "Draft Q4 hiring plan",
          "detail": "High-priority open task",
          "status": "BLOCKED",
          "severity": "HIGH",
          "sourceRefs": [
            "task-fact-4"
          ],
          "recommendationOnly": true
        },
        {
          "id": "primary_focus-meeting-fact-1",
          "label": "Weekly sync with Acme",
          "detail": "Meeting starts 2026-09-18 14:00 (Asia/Dhaka)",
          "status": "SCHEDULED",
          "severity": "INFO",
          "sourceRefs": [
            "meeting-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "primary_focus-rec-2690a553b3ec",
          "label": "Confirm the Acme pricing position before the weekly sync",
          "detail": "The Acme meeting flagged pricing concerns and the quotation review is due today.",
          "severity": "HIGH",
          "sourceRefs": [
            "task-fact-1",
            "meeting-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "overnight_movements",
      "title": "Overnight Movements",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "3 items from the supplied facts. Partial data (Source analyses): covers only the supplied records, not the whole organization.",
      "items": [
        {
          "id": "overnight_movements-proposal-fact-3",
          "label": "Proposal failed: Send the quotation",
          "detail": "Updated 2026-09-18 04:10 (Asia/Dhaka)",
          "status": "FAILED",
          "severity": "HIGH",
          "sourceRefs": [
            "proposal-fact-3"
          ],
          "recommendationOnly": true
        },
        {
          "id": "overnight_movements-analysis-fact-1",
          "label": "Analyzed Google Meet: Google Meet with Acme",
          "detail": "Acme raised pricing concerns about the renewal. (this Google Meet only)",
          "status": "ANALYZED",
          "severity": "INFO",
          "sourceRefs": [
            "analysis-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "overnight_movements-task-fact-3",
          "label": "Completed: Publish September newsletter",
          "detail": "Completed 2026-09-18 02:15 (Asia/Dhaka)",
          "status": "DONE",
          "severity": "INFO",
          "sourceRefs": [
            "task-fact-3"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "ceo_action_items",
      "title": "CEO Action Items",
      "kind": "DECISION_CARDS",
      "availability": "AVAILABLE",
      "summary": "3 items from the supplied facts.",
      "items": [
        {
          "id": "ceo_action_items-proposal-fact-3",
          "label": "Retry: Send the quotation (task)",
          "detail": "Execution failed: The assignee is no longer a member of this organization.",
          "status": "FAILED",
          "severity": "HIGH",
          "sourceRefs": [
            "proposal-fact-3"
          ],
          "recommendationOnly": false,
          "proposalId": "66ee9bdfa847ea856c7b41d5",
          "proposalAction": "RETRY"
        },
        {
          "id": "ceo_action_items-proposal-fact-1",
          "label": "Approve: Project meeting with Hassan (meeting)",
          "detail": "Awaiting approval in Main Backend",
          "status": "PENDING",
          "severity": "MEDIUM",
          "sourceRefs": [
            "proposal-fact-1"
          ],
          "recommendationOnly": false,
          "proposalId": "66ee9bdfa847ea856c7b41d2",
          "proposalAction": "APPROVE"
        },
        {
          "id": "ceo_action_items-proposal-fact-2",
          "label": "Answer open questions: Google Meet with Hassan (meeting)",
          "detail": "What email address should be used to invite Hassan?",
          "status": "NEEDS_CLARIFICATION",
          "severity": "MEDIUM",
          "sourceRefs": [
            "proposal-fact-2"
          ],
          "recommendationOnly": true,
          "proposalId": "66ee9bdfa847ea856c7b41d3"
        }
      ]
    },
    {
      "id": "pipeline_revenue",
      "title": "Pipeline & Revenue",
      "kind": "METRIC_GRID",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "pipeline_revenue-sales-fact-1",
          "label": "Open pipeline value",
          "detail": "Sum of the amount of 6 open CRM opportunities (sales-opportunity records) at 2026-09-18T05:00Z.",
          "value": 48000,
          "unit": "CURRENCY_USD",
          "sourceRefs": [
            "sales-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "client_health",
      "title": "Client Health",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "The only customer signal is one Acme meeting that flagged pricing concerns. Partial data (Source analyses): covers only the supplied records, not the whole organization. Not supplied: Customers.",
      "items": [
        {
          "id": "client_health-analysis-fact-1",
          "label": "Source-level signal: Google Meet with Acme",
          "detail": "Risk HIGH in this single Google Meet only; not a customer-wide trend.",
          "status": "RISK_HIGH",
          "severity": "HIGH",
          "sourceRefs": [
            "analysis-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "operational_status",
      "title": "Operational Status",
      "kind": "AGENT_CARDS",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Agent activity. This section is unavailable. The agent catalog lists assignable agents only; it is not evidence of uptime, health, or workload.",
      "items": []
    },
    {
      "id": "financial_pulse",
      "title": "Financial Pulse",
      "kind": "METRIC_GRID",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Finance. This section is unavailable.",
      "items": []
    },
    {
      "id": "vendor_accountability",
      "title": "Vendor Accountability",
      "kind": "LIST",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Vendors. This section is unavailable.",
      "items": []
    },
    {
      "id": "marketing_growth",
      "title": "Marketing & Growth",
      "kind": "METRIC_GRID",
      "availability": "PARTIAL",
      "summary": "1 item from the supplied facts. Partial data (Marketing): covers only the supplied records, not the whole organization.",
      "items": [
        {
          "id": "marketing_growth-marketing-fact-1",
          "label": "September newsletter open rate",
          "value": 38.5,
          "unit": "PERCENT",
          "sourceRefs": [
            "marketing-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "design_status",
      "title": "Design Status",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "1 item from the supplied facts. Partial data (Product/design): covers only the supplied records, not the whole organization.",
      "items": [
        {
          "id": "design_status-design-fact-1",
          "label": "Pricing page redesign",
          "detail": "Awaiting CEO feedback on the second draft.",
          "status": "IN_REVIEW",
          "sourceRefs": [
            "design-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "ceo_notes",
      "title": "CEO Notes",
      "kind": "TEXT",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "ceo_notes-note-fact-1",
          "label": "Prioritize the Acme renewal",
          "detail": "Focus the team on retaining Acme before starting new outreach.",
          "sourceRefs": [
            "note-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    }
  ],
  "sourceRefs": [
    {
      "ref": "task-fact-1",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4101",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "task-fact-2",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4102",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "meeting-fact-1",
      "sourceType": "MEETING",
      "sourceId": "66dd9bdfa847ea856c7b4201",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "proposal-fact-1",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d2",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "task-fact-4",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4104",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "proposal-fact-3",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d5",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "analysis-fact-1",
      "sourceType": "SOURCE_ANALYSIS",
      "sourceId": "6aa8cd0bfbd336c941c82f89",
      "capturedAt": "2026-09-17T19:05:00.000Z"
    },
    {
      "ref": "task-fact-3",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4103",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "proposal-fact-2",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d3",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "sales-fact-1",
      "sourceType": "DERIVED_AGGREGATE",
      "sourceId": "agg-open-pipeline-2026-09-18",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    },
    {
      "ref": "marketing-fact-1",
      "sourceType": "MARKETING_METRIC",
      "sourceId": "66dd9bdfa847ea856c7b4301",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    },
    {
      "ref": "design-fact-1",
      "sourceType": "DESIGN_ITEM",
      "sourceId": "66dd9bdfa847ea856c7b4401",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    },
    {
      "ref": "note-fact-1",
      "sourceType": "STRATEGIC_NOTE",
      "sourceId": "66dd9bdfa847ea856c7b4501",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    }
  ],
  "confidence": 0.67
}
```

### 4.5 `TEAM_CHALLENGES` response (all 12 sections)

Request: identical to §4.4 except for these fields:

- `"briefingType": "TEAM_CHALLENGES"`
- `"jobId"` and `"idempotencyKey"`:
  `"briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-team-challenges-2026-09-17"`

The narrative mode is deterministic.

```json
{
  "jobId": "briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-team-challenges-2026-09-17",
  "briefingType": "TEAM_CHALLENGES",
  "period": {
    "start": "2026-09-17T18:00:00.000Z",
    "end": "2026-09-18T18:00:00.000Z",
    "timezone": "Asia/Dhaka"
  },
  "summary": "Tasks completed: 1. Overdue tasks: 1. Proposals awaiting approval: 1. Failed executions: 1. Partial data only: Source analyses. Not supplied: Customers, Support, Finance, Vendors.",
  "trajectory": "UNKNOWN",
  "headlineMetrics": [
    {
      "key": "tasks_completed",
      "label": "Tasks completed",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "INFO",
      "sourceRefs": [
        "task-fact-3"
      ]
    },
    {
      "key": "overdue_tasks",
      "label": "Overdue tasks",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "HIGH",
      "sourceRefs": [
        "task-fact-2"
      ]
    },
    {
      "key": "pending_approvals",
      "label": "Proposals awaiting approval",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "MEDIUM",
      "sourceRefs": [
        "proposal-fact-1"
      ]
    },
    {
      "key": "failed_executions",
      "label": "Failed executions",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "HIGH",
      "sourceRefs": [
        "proposal-fact-3"
      ]
    }
  ],
  "sections": [
    {
      "id": "completed_milestones",
      "title": "Completed Milestones",
      "kind": "LIST",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "completed_milestones-task-fact-3",
          "label": "Publish September newsletter",
          "detail": "Completed 2026-09-18 02:15 (Asia/Dhaka)",
          "status": "DONE",
          "severity": "INFO",
          "sourceRefs": [
            "task-fact-3"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "ceo_action_items",
      "title": "CEO Action Items",
      "kind": "DECISION_CARDS",
      "availability": "AVAILABLE",
      "summary": "3 items from the supplied facts.",
      "items": [
        {
          "id": "ceo_action_items-proposal-fact-3",
          "label": "Retry: Send the quotation (task)",
          "detail": "Execution failed: The assignee is no longer a member of this organization.",
          "status": "FAILED",
          "severity": "HIGH",
          "sourceRefs": [
            "proposal-fact-3"
          ],
          "recommendationOnly": false,
          "proposalId": "66ee9bdfa847ea856c7b41d5",
          "proposalAction": "RETRY"
        },
        {
          "id": "ceo_action_items-proposal-fact-1",
          "label": "Approve: Project meeting with Hassan (meeting)",
          "detail": "Awaiting approval in Main Backend",
          "status": "PENDING",
          "severity": "MEDIUM",
          "sourceRefs": [
            "proposal-fact-1"
          ],
          "recommendationOnly": false,
          "proposalId": "66ee9bdfa847ea856c7b41d2",
          "proposalAction": "APPROVE"
        },
        {
          "id": "ceo_action_items-proposal-fact-2",
          "label": "Answer open questions: Google Meet with Hassan (meeting)",
          "detail": "What email address should be used to invite Hassan?",
          "status": "NEEDS_CLARIFICATION",
          "severity": "MEDIUM",
          "sourceRefs": [
            "proposal-fact-2"
          ],
          "recommendationOnly": true,
          "proposalId": "66ee9bdfa847ea856c7b41d3"
        }
      ]
    },
    {
      "id": "next_day_decisions",
      "title": "Next-Day Decisions",
      "kind": "DECISION_CARDS",
      "availability": "AVAILABLE",
      "summary": "2 items from the supplied facts.",
      "items": [
        {
          "id": "next_day_decisions-task-fact-4",
          "label": "Prepare: Draft Q4 hiring plan",
          "detail": "Due 2026-09-19 16:00 (Asia/Dhaka)",
          "status": "DUE_NEXT_DAY",
          "severity": "HIGH",
          "sourceRefs": [
            "task-fact-4"
          ],
          "recommendationOnly": true
        },
        {
          "id": "next_day_decisions-proposal-fact-2",
          "label": "Answer open questions: Google Meet with Hassan (meeting)",
          "detail": "What email address should be used to invite Hassan?",
          "status": "NEEDS_CLARIFICATION",
          "severity": "MEDIUM",
          "sourceRefs": [
            "proposal-fact-2"
          ],
          "recommendationOnly": true,
          "proposalId": "66ee9bdfa847ea856c7b41d3"
        }
      ]
    },
    {
      "id": "key_risks",
      "title": "Key Risks",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "3 items from the supplied facts. Partial data (Source analyses): covers only the supplied records, not the whole organization. Not supplied: Customers, Support.",
      "items": [
        {
          "id": "key_risks-analysis-fact-1",
          "label": "Source-level signal: Google Meet with Acme",
          "detail": "Risk HIGH in this single Google Meet only; not a customer-wide trend.",
          "status": "RISK_HIGH",
          "severity": "HIGH",
          "sourceRefs": [
            "analysis-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "key_risks-proposal-fact-3",
          "label": "Execution failed: Send the quotation (task)",
          "status": "FAILED",
          "severity": "HIGH",
          "sourceRefs": [
            "proposal-fact-3"
          ],
          "recommendationOnly": true
        },
        {
          "id": "key_risks-task-fact-2",
          "label": "Overdue: Prepare vendor contract renewal",
          "detail": "Was due 2026-09-16 18:00 (Asia/Dhaka)",
          "status": "OVERDUE",
          "severity": "HIGH",
          "sourceRefs": [
            "task-fact-2"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "strategic_blockers",
      "title": "Strategic Blockers",
      "kind": "LIST",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "strategic_blockers-task-fact-4",
          "label": "Draft Q4 hiring plan",
          "detail": "Waiting for budget approval",
          "status": "BLOCKED",
          "severity": "HIGH",
          "sourceRefs": [
            "task-fact-4"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "financial_movements",
      "title": "Financial Movements",
      "kind": "METRIC_GRID",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Finance. This section is unavailable.",
      "items": []
    },
    {
      "id": "operational_metrics",
      "title": "Operational Metrics",
      "kind": "METRIC_GRID",
      "availability": "AVAILABLE",
      "summary": "6 items from the supplied facts.",
      "items": [
        {
          "id": "operational_metrics-open-tasks",
          "label": "Open tasks",
          "severity": "INFO",
          "value": 3,
          "unit": "COUNT",
          "sourceRefs": [
            "task-fact-1",
            "task-fact-2",
            "task-fact-4"
          ],
          "recommendationOnly": true
        },
        {
          "id": "operational_metrics-tasks-completed",
          "label": "Tasks completed in period",
          "severity": "INFO",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "task-fact-3"
          ],
          "recommendationOnly": true
        },
        {
          "id": "operational_metrics-overdue-tasks",
          "label": "Overdue tasks",
          "severity": "HIGH",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "task-fact-2"
          ],
          "recommendationOnly": true
        },
        {
          "id": "operational_metrics-meetings-in-period",
          "label": "Meetings in period",
          "severity": "INFO",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "meeting-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "operational_metrics-pending-approvals",
          "label": "Proposals awaiting approval",
          "severity": "INFO",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "proposal-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "operational_metrics-failed-executions",
          "label": "Failed executions",
          "severity": "HIGH",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "proposal-fact-3"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "vendor_performance",
      "title": "Vendor Performance",
      "kind": "LIST",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Vendors. This section is unavailable.",
      "items": []
    },
    {
      "id": "priority_alignment",
      "title": "Priority Alignment",
      "kind": "PROGRESS",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "priority_alignment-high-priority-completion",
          "label": "High-priority tasks completed",
          "detail": "0 of 2 completed",
          "severity": "INFO",
          "value": 0.0,
          "unit": "PERCENT",
          "sourceRefs": [
            "task-fact-1",
            "task-fact-4"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "team_accountability",
      "title": "Team Accountability",
      "kind": "LIST",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "team_accountability-owner-4c2524254108",
          "label": "Nadia Rahman",
          "detail": "Overdue open tasks",
          "severity": "HIGH",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "task-fact-2"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "escalations",
      "title": "Escalations",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "1 item from the supplied facts. Not supplied: Support.",
      "items": [
        {
          "id": "escalations-proposal-fact-3",
          "label": "Execution failed: Send the quotation (task)",
          "detail": "Retry or reject it from CEO Action Items",
          "status": "FAILED",
          "severity": "HIGH",
          "sourceRefs": [
            "proposal-fact-3"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "ceo_notes",
      "title": "CEO Notes",
      "kind": "TEXT",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "ceo_notes-note-fact-1",
          "label": "Prioritize the Acme renewal",
          "detail": "Focus the team on retaining Acme before starting new outreach.",
          "sourceRefs": [
            "note-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    }
  ],
  "sourceRefs": [
    {
      "ref": "task-fact-3",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4103",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "task-fact-2",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4102",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "proposal-fact-1",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d2",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "proposal-fact-3",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d5",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "proposal-fact-2",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d3",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "task-fact-4",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4104",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "analysis-fact-1",
      "sourceType": "SOURCE_ANALYSIS",
      "sourceId": "6aa8cd0bfbd336c941c82f89",
      "capturedAt": "2026-09-17T19:05:00.000Z"
    },
    {
      "ref": "task-fact-1",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4101",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "meeting-fact-1",
      "sourceType": "MEETING",
      "sourceId": "66dd9bdfa847ea856c7b4201",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "note-fact-1",
      "sourceType": "STRATEGIC_NOTE",
      "sourceId": "66dd9bdfa847ea856c7b4501",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    }
  ],
  "confidence": 0.78
}
```

### 4.6 `WEEKLY_REVIEW` response (all 12 sections)

Request: identical to §4.4 except for these fields:

- `"briefingType": "WEEKLY_REVIEW"`
- `"period"`: `{ "start": "2026-09-13T18:00:00.000Z", "end": "2026-09-20T18:00:00.000Z", "timezone": "Asia/Dhaka" }`
- `"jobId"` and `"idempotencyKey"`:
  `"briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-weekly-review-2026-09-13"`

The narrative mode is deterministic.

```json
{
  "jobId": "briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-weekly-review-2026-09-13",
  "briefingType": "WEEKLY_REVIEW",
  "period": {
    "start": "2026-09-13T18:00:00.000Z",
    "end": "2026-09-20T18:00:00.000Z",
    "timezone": "Asia/Dhaka"
  },
  "summary": "Tasks completed: 1. Meetings this week: 1. Proposals executed: 1. Proposals awaiting approval: 1. Partial data only: Source analyses, Marketing, Product/design. Not supplied: ROI, Customers, Agent activity, AI quality, Finance, Vendors.",
  "trajectory": "UNKNOWN",
  "headlineMetrics": [
    {
      "key": "tasks_completed",
      "label": "Tasks completed",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "INFO",
      "sourceRefs": [
        "task-fact-3"
      ]
    },
    {
      "key": "meetings_in_period",
      "label": "Meetings this week",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "INFO",
      "sourceRefs": [
        "meeting-fact-1"
      ]
    },
    {
      "key": "proposals_executed",
      "label": "Proposals executed",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "INFO",
      "sourceRefs": [
        "proposal-fact-4"
      ]
    },
    {
      "key": "pending_approvals",
      "label": "Proposals awaiting approval",
      "value": 1,
      "unit": "COUNT",
      "direction": "UNKNOWN",
      "severity": "MEDIUM",
      "sourceRefs": [
        "proposal-fact-1"
      ]
    }
  ],
  "sections": [
    {
      "id": "executive_summary",
      "title": "Executive Summary",
      "kind": "TEXT",
      "availability": "PARTIAL",
      "summary": "5 items from the supplied facts. Partial data (Source analyses): covers only the supplied records, not the whole organization.",
      "items": [
        {
          "id": "executive_summary-open-tasks",
          "label": "Open tasks",
          "severity": "INFO",
          "value": 3,
          "unit": "COUNT",
          "sourceRefs": [
            "task-fact-1",
            "task-fact-2",
            "task-fact-4"
          ],
          "recommendationOnly": true
        },
        {
          "id": "executive_summary-tasks-completed",
          "label": "Tasks completed in period",
          "severity": "INFO",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "task-fact-3"
          ],
          "recommendationOnly": true
        },
        {
          "id": "executive_summary-meetings-in-period",
          "label": "Meetings in period",
          "severity": "INFO",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "meeting-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "executive_summary-pending-approvals",
          "label": "Proposals awaiting approval",
          "severity": "INFO",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "proposal-fact-1"
          ],
          "recommendationOnly": true
        },
        {
          "id": "executive_summary-failed-executions",
          "label": "Failed executions",
          "severity": "HIGH",
          "value": 1,
          "unit": "COUNT",
          "sourceRefs": [
            "proposal-fact-3"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "roi_efficiency",
      "title": "ROI & Efficiency",
      "kind": "METRIC_GRID",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: ROI. This section is unavailable.",
      "items": []
    },
    {
      "id": "sales_revenue",
      "title": "Sales & Revenue",
      "kind": "METRIC_GRID",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "sales_revenue-sales-fact-1",
          "label": "Open pipeline value",
          "detail": "Sum of the amount of 6 open CRM opportunities (sales-opportunity records) at 2026-09-18T05:00Z.",
          "value": 48000,
          "unit": "CURRENCY_USD",
          "sourceRefs": [
            "sales-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "client_health",
      "title": "Client Health",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "1 item from the supplied facts. Partial data (Source analyses): covers only the supplied records, not the whole organization. Not supplied: Customers.",
      "items": [
        {
          "id": "client_health-analysis-fact-1",
          "label": "Source-level signal: Google Meet with Acme",
          "detail": "Risk HIGH in this single Google Meet only; not a customer-wide trend.",
          "status": "RISK_HIGH",
          "severity": "HIGH",
          "sourceRefs": [
            "analysis-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "delivery_milestones",
      "title": "Delivery Milestones",
      "kind": "PROGRESS",
      "availability": "AVAILABLE",
      "summary": "2 items from the supplied facts.",
      "items": [
        {
          "id": "delivery_milestones-tasks-due-completion",
          "label": "Tasks due in period completed",
          "detail": "1 of 4 completed",
          "severity": "INFO",
          "value": 25.0,
          "unit": "PERCENT",
          "sourceRefs": [
            "task-fact-1",
            "task-fact-2",
            "task-fact-3",
            "task-fact-4"
          ],
          "recommendationOnly": true
        },
        {
          "id": "delivery_milestones-task-fact-3",
          "label": "Publish September newsletter",
          "detail": "Completed 2026-09-18 02:15 (Asia/Dhaka)",
          "status": "DONE",
          "severity": "INFO",
          "sourceRefs": [
            "task-fact-3"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "marketing_growth",
      "title": "Marketing & Growth",
      "kind": "METRIC_GRID",
      "availability": "PARTIAL",
      "summary": "1 item from the supplied facts. Partial data (Marketing): covers only the supplied records, not the whole organization.",
      "items": [
        {
          "id": "marketing_growth-marketing-fact-1",
          "label": "September newsletter open rate",
          "value": 38.5,
          "unit": "PERCENT",
          "sourceRefs": [
            "marketing-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "product_creative",
      "title": "Product & Creative",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "1 item from the supplied facts. Partial data (Product/design): covers only the supplied records, not the whole organization.",
      "items": [
        {
          "id": "product_creative-design-fact-1",
          "label": "Pricing page redesign",
          "detail": "Awaiting CEO feedback on the second draft.",
          "status": "IN_REVIEW",
          "sourceRefs": [
            "design-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "ai_system_health",
      "title": "AI System Health",
      "kind": "AGENT_CARDS",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Agent activity, AI quality. This section is unavailable. The agent catalog lists assignable agents only; it is not evidence of uptime, health, or workload.",
      "items": []
    },
    {
      "id": "financial_movements",
      "title": "Financial Movements",
      "kind": "METRIC_GRID",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Finance. This section is unavailable.",
      "items": []
    },
    {
      "id": "vendor_performance",
      "title": "Vendor Performance",
      "kind": "LIST",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Vendors. This section is unavailable.",
      "items": []
    },
    {
      "id": "strategic_shift",
      "title": "Strategic Shift",
      "kind": "TEXT",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "strategic_shift-note-fact-1",
          "label": "Prioritize the Acme renewal",
          "detail": "Focus the team on retaining Acme before starting new outreach.",
          "sourceRefs": [
            "note-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    },
    {
      "id": "ceo_notes",
      "title": "CEO Notes",
      "kind": "TEXT",
      "availability": "AVAILABLE",
      "summary": "1 item from the supplied facts.",
      "items": [
        {
          "id": "ceo_notes-note-fact-1",
          "label": "Prioritize the Acme renewal",
          "detail": "Focus the team on retaining Acme before starting new outreach.",
          "sourceRefs": [
            "note-fact-1"
          ],
          "recommendationOnly": true
        }
      ]
    }
  ],
  "sourceRefs": [
    {
      "ref": "task-fact-3",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4103",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "meeting-fact-1",
      "sourceType": "MEETING",
      "sourceId": "66dd9bdfa847ea856c7b4201",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "proposal-fact-4",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d6",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "proposal-fact-1",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d2",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "task-fact-1",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4101",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "task-fact-2",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4102",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "task-fact-4",
      "sourceType": "TASK",
      "sourceId": "66dd9bdfa847ea856c7b4104",
      "capturedAt": "2026-09-18T05:30:00.000Z"
    },
    {
      "ref": "proposal-fact-3",
      "sourceType": "AI_ACTION_PROPOSAL",
      "sourceId": "66ee9bdfa847ea856c7b41d5",
      "capturedAt": "2026-09-18T05:45:00.000Z"
    },
    {
      "ref": "sales-fact-1",
      "sourceType": "DERIVED_AGGREGATE",
      "sourceId": "agg-open-pipeline-2026-09-18",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    },
    {
      "ref": "analysis-fact-1",
      "sourceType": "SOURCE_ANALYSIS",
      "sourceId": "6aa8cd0bfbd336c941c82f89",
      "capturedAt": "2026-09-17T19:05:00.000Z"
    },
    {
      "ref": "marketing-fact-1",
      "sourceType": "MARKETING_METRIC",
      "sourceId": "66dd9bdfa847ea856c7b4301",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    },
    {
      "ref": "design-fact-1",
      "sourceType": "DESIGN_ITEM",
      "sourceId": "66dd9bdfa847ea856c7b4401",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    },
    {
      "ref": "note-fact-1",
      "sourceType": "STRATEGIC_NOTE",
      "sourceId": "66dd9bdfa847ea856c7b4501",
      "capturedAt": "2026-09-18T05:00:00.000Z"
    }
  ],
  "confidence": 0.65
}
```

### 4.7 `409` idempotency conflict

Request: the §4.4 request sent again with the same `idempotencyKey`, but with
`facts.tasks.items[0].data.priority` changed from `"HIGH"` to `"LOW"`. Response:

```json
{
  "detail": "idempotencyKey 'briefing-66cc9bdfa847ea856c7b41b0-scope-owner-all-today-2026-09-17' was already used with different canonical input for this organization."
}
```

A retry of the unchanged §4.4 request returns the stored §4.4 response, even with a new
`generatedAt`.

### 4.8 Unavailable-data example

A member whose scope covers only Tasks, Meetings, and proposals. All three are known to
be empty; every other category is omitted.

Request:

```json
{
  "schemaVersion": "1.0",
  "jobId": "briefing-66cc9bdfa847ea856c7b41b0-scope-member-ops-today-2026-09-17",
  "idempotencyKey": "briefing-66cc9bdfa847ea856c7b41b0-scope-member-ops-today-2026-09-17",
  "organizationId": "66cc9bdfa847ea856c7b41b0",
  "briefingType": "TODAY",
  "period": {
    "start": "2026-09-17T18:00:00.000Z",
    "end": "2026-09-18T18:00:00.000Z",
    "timezone": "Asia/Dhaka"
  },
  "requester": {
    "userId": "66cc9bdfa847ea856c7b41d5",
    "name": "Rifat Hossain",
    "language": "en",
    "scopeHash": "scope-member-ops"
  },
  "organization": {
    "name": "Example Ltd.",
    "industry": "Software"
  },
  "agents": [
    {
      "id": "66cc9bdfa847ea856c7b41a1",
      "name": "Layla",
      "type": "CHIEF_OF_STAFF",
      "status": "ACTIVE"
    }
  ],
  "facts": {
    "tasks": {
      "availability": "AVAILABLE",
      "items": []
    },
    "meetings": {
      "availability": "AVAILABLE",
      "items": []
    },
    "actionProposals": {
      "availability": "AVAILABLE",
      "items": []
    }
  },
  "generatedAt": "2026-09-18T06:00:00.000Z"
}
```

Response `200`, not `422`. Known zeros are `AVAILABLE` with no items. The omitted
domains are `UNAVAILABLE`, and there are no headline metrics.

```json
{
  "jobId": "briefing-66cc9bdfa847ea856c7b41b0-scope-member-ops-today-2026-09-17",
  "briefingType": "TODAY",
  "period": {
    "start": "2026-09-17T18:00:00.000Z",
    "end": "2026-09-18T18:00:00.000Z",
    "timezone": "Asia/Dhaka"
  },
  "summary": "No headline counts are above zero in the supplied facts. Not supplied: Source analyses, Sales, Customers, Agent activity, Finance, Vendors, Marketing, Product/design, Strategic notes.",
  "trajectory": "UNKNOWN",
  "headlineMetrics": [],
  "sections": [
    {
      "id": "primary_focus",
      "title": "Today's Primary Focus",
      "kind": "LIST",
      "availability": "AVAILABLE",
      "summary": "No overdue, due-today, or high-priority open tasks and no meetings today.",
      "items": []
    },
    {
      "id": "overnight_movements",
      "title": "Overnight Movements",
      "kind": "LIST",
      "availability": "PARTIAL",
      "summary": "Nothing found in the supplied records. Not supplied: Source analyses.",
      "items": []
    },
    {
      "id": "ceo_action_items",
      "title": "CEO Action Items",
      "kind": "DECISION_CARDS",
      "availability": "AVAILABLE",
      "summary": "No proposals are awaiting a decision.",
      "items": []
    },
    {
      "id": "pipeline_revenue",
      "title": "Pipeline & Revenue",
      "kind": "METRIC_GRID",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Sales. This section is unavailable.",
      "items": []
    },
    {
      "id": "client_health",
      "title": "Client Health",
      "kind": "LIST",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Customers, Source analyses. This section is unavailable.",
      "items": []
    },
    {
      "id": "operational_status",
      "title": "Operational Status",
      "kind": "AGENT_CARDS",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Agent activity. This section is unavailable. The agent catalog lists assignable agents only; it is not evidence of uptime, health, or workload.",
      "items": []
    },
    {
      "id": "financial_pulse",
      "title": "Financial Pulse",
      "kind": "METRIC_GRID",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Finance. This section is unavailable.",
      "items": []
    },
    {
      "id": "vendor_accountability",
      "title": "Vendor Accountability",
      "kind": "LIST",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Vendors. This section is unavailable.",
      "items": []
    },
    {
      "id": "marketing_growth",
      "title": "Marketing & Growth",
      "kind": "METRIC_GRID",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Marketing. This section is unavailable.",
      "items": []
    },
    {
      "id": "design_status",
      "title": "Design Status",
      "kind": "LIST",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Product/design. This section is unavailable.",
      "items": []
    },
    {
      "id": "ceo_notes",
      "title": "CEO Notes",
      "kind": "TEXT",
      "availability": "UNAVAILABLE",
      "summary": "Not supplied: Strategic notes. This section is unavailable.",
      "items": []
    }
  ],
  "sourceRefs": [],
  "confidence": 0.51
}
```

---

## 5. Differences from `ai_backend_impmentation_based_on_request.md`

| Item | Before | Now |
| --- | --- | --- |
| analyze-source response for `USER_MESSAGE` | `{ requestId, source, actions, analysis }` | Same, plus `assistantMessage { responseId, content, agent }` (placed after `source`) |
| analyze-source response for other sources | `{ requestId, source, actions, analysis }` | Unchanged; `assistantMessage` is never present |
| `analysis.customerIntelligence.riskLevel` values | `LOW`, `MEDIUM`, `HIGH`, `CRITICAL` | Adds `UNKNOWN`. With `UNKNOWN`, `healthScore` is always `50`. |
| Empty-source `analysis` (§4.5) | `riskLevel: "LOW"`, `healthScore: 50` | `riskLevel: "UNKNOWN"`, `healthScore: 50` |
| Model returned an invalid or missing risk level | Fell back to `"MEDIUM"` | Falls back to `"UNKNOWN"` with `healthScore: 50` |
| `USER_MESSAGE` with no text and no readable attachment | `actions: []`, empty analysis | Same, plus an `assistantMessage` saying the file was not read (still no model call) |
| New `502` cause | Model failed, or returned no structured result | Also: `USER_MESSAGE` where the model wrote no reply and proposed no actions |
| "Due tomorrow" example (§4.5) | Stated `2026-09-16T17:59:59.000Z` for "due tomorrow" on 2026-09-16 in `Asia/Dhaka`. **That was wrong.** | `2026-09-17T17:59:59.000Z`. Today/tomorrow/day-after-tomorrow are resolved from `occurredAt` in `effectiveTimezone`, overriding a model that resolved them from the UTC date. An explicit date or weekday in the evidence is never overridden. |
| Prompt reference line | Local date and time only | Also states the local "today" and "tomorrow" dates |
| `context.facts` | Not defined | Optional; rendered to the model with availability semantics |
| Attachments without text | Silently skipped | Listed to the model as "not read", and named in the reply |
| Email | Could be a `CREATE_TASK` or appear in `analysis.summary` | Same, plus an optional labeled, unsaved suggestion in `assistantMessage.content`. Still never an action. |
| §10 "other routes" | Listed `POST /api/v1/ai/chief-of-staff/briefings` | That legacy route is **unchanged and not equivalent**: it takes `{briefingId, type: DAILY/...}`, pulls its own data, and posts results back to Main Backend. Do not use it. The canonical route is the new `POST /api/v1/ai/briefings/generate`. No alias was added. |
| New route | none | `POST /api/v1/ai/briefings/generate` (§2.4) |
| Briefing errors | n/a | `400` for validation (analyze-source still returns `422`), and `401` for a wrong secret (analyze-source still returns `403`) |
| Timeout advice (§3) | "Raise the Main Backend timeout to 90-120 s" | Measured chat analysis at 2.9-8.6 s. Keep the retry-safe replay behavior. Long transcripts were not re-measured, so the earlier advice still applies to meeting sources. |
| Configuration | n/a | New `BRIEFING_*` settings in `.env.example`; optional `redis` extra |

---

## 6. Compatibility statement

Unchanged:

- **Request formats:** all existing request bodies for analyze-source, refine, and
  agent events.
- **Authentication:** the header, and the existing `401`/`403` split on the older
  routes.
- **Actions:** action ID format (`task-NNN`, `meeting-NNN`), clarification question IDs
  and wording, and the payload whitelists.
- **Behavior:** timezone precedence, meeting defaults, agent selection for actions,
  the refinement invariants, and the analyze-source response cache.
- **Agent catalog:** bootstrap and reconciliation.
- **Legacy routes:** `/ai/chief-of-staff/reply`, `/ai/chief-of-staff/briefings`,
  heartbeat, and job events.

The only observable changes for existing callers are:

1. the new optional `assistantMessage` on `USER_MESSAGE`;
2. `riskLevel: "UNKNOWN"`, with `healthScore: 50`, where risk cannot be grounded;
3. the corrected relative-date resolution.

A Main Backend that ignores unknown response fields and accepts `UNKNOWN` as a
non-empty `riskLevel` string keeps working unchanged. The contract says Main Backend
uppercases and accepts any non-empty string.

---

## 7. Tests run and verification status

Command: `.venv/Scripts/python.exe -m pytest -q` → **139 passed** (in about 2 s).

| File | Tests | Covers |
| --- | --- | --- |
| `tests/test_ai_jobs.py` (existing) | 28 | analyze-source, refine, agent events, auth, catalog `503`, legacy reply. All still pass unchanged. |
| `tests/test_agent_catalog.py` (existing) | 11 | Catalog bootstrap and reconciliation. Unchanged, passing. |
| Other existing files | 52 | Unchanged, passing |
| `tests/test_chief_of_staff_chat.py` (new) | 15 | See the chat list below |
| `tests/test_executive_briefings.py` (new) | 33 | See the briefing list below |

What `tests/test_chief_of_staff_chat.py` covers:

- non-actionable reply with a full `analysis`;
- actionable reply with a full Task and Meeting;
- replay and stable IDs;
- non-message source has no reply (route and schema);
- execution-claim filter;
- unsaved email suggestion;
- file-only limitation;
- unread-attachment note;
- `context.facts` passed through;
- disabled `CHIEF_OF_STAFF` never assigned;
- no reply and no actions returns `502`;
- the Asia/Dhaka "tomorrow" boundary (`2026-09-17T17:59:59.000Z`), plus the case where
  an explicit date is kept;
- chat-proposal refinement keeps identity and the unanswered email question.

What `tests/test_executive_briefings.py` covers:

- all required sections for each type, in order;
- `TODAY`, `TEAM_CHALLENGES`, and `WEEKLY_REVIEW` content;
- decision cards use only real proposal IDs;
- unavailable domains, and an omitted category, still return `200`;
- partial call data is not generalized;
- platform billing is excluded from revenue;
- known zero;
- agent catalog is not treated as health;
- the validator rejects invented refs, invented proposal IDs, upgraded availability,
  and out-of-category refs;
- model output with invented refs, numbers, or claims is dropped;
- replay (with a new `generatedAt`), `409` on changed facts, `409` on changed
  `scopeHash`;
- a failed generation releases its claim;
- `429` mapping;
- Redis store shared by two replica instances, with an exclusive claim;
- `401` on a missing or wrong secret;
- ten `400` validation cases.

Live checks (OpenAI, synthetic fixtures): five analyze-source calls took 2.9-8.6 s. All
returned schema-valid bodies with the expected actions and questions, `UNKNOWN` risk,
and no execution claims. Two `TODAY` briefings with the narrative stage took 8.1-8.5 s
and passed the contract self-check.

**Not verified:**

- against a live Main Backend (parsing and persisting `assistantMessage`, the briefing
  job, the approval UI);
- against a real Redis server. Only `fakeredis` was tested; Docker was not running;
- in a multi-replica deployment;
- latency for long meeting transcripts and under production load;
- whether a request keeps running on the deployed host after Main Backend's 30 s
  timeout disconnects the client;
- how a live model behaves across many varied chat questions (only the two fixture
  messages were sampled).
