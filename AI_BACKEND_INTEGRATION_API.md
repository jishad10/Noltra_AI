# AI Backend API for the Main Backend

Status: implemented and tested against "Main Backend <-> AI Backend integration contract" (reviewed 2026-09-15)
Updated: 2026-09-15
Base URL: `{AI_SERVICE_URL}` (all routes below are under `/api/v1`)

This document lists every AI Backend route the Main Backend calls, with the exact
request it accepts and the raw response it returns. It also lists the one Main
Backend route the AI Backend calls. Where the AI Backend makes a decision the
contract leaves open, that decision is stated under "Behavior the Main Backend
should know".

## 1. Summary

| Direction | Method and route | Purpose | Success response |
| --- | --- | --- | --- |
| Main -> AI | `POST /api/v1/ai/jobs/analyze-source` | Analyze a meeting, call, or user message | `200 { requestId, source, actions, analysis }` |
| Main -> AI | `POST /api/v1/ai/actions/refine` | Apply one clarification answer to one proposal | `200 { action }` |
| Main -> AI | `POST /api/v1/ai/agents/events` | Incremental agent catalog change | `200 { eventId, accepted: true }` |
| AI -> Main | `GET /api/v1/ai-internal/agents?limit=100&cursor=...` | Catalog bootstrap and reconciliation | Main Backend envelope `{ success, data: { items, nextCursor } }` |

The AI Backend never calls `/tasks`, `/meetings`, `/calendar/events`,
`/ai-actions/proposals`, or any source-context route. Analyze and refine read only
what is in the request body.

## 2. Wire rules

Every request in both directions:

```http
x-ai-actions-secret: <shared secret>
Content-Type: application/json
```

- AI Backend env var: `AI_ACTIONS_SHARED_SECRET` (same value as Main Backend `AI_SERVICE_SHARED_SECRET`).
- AI Backend env var for the Main Backend base URL: `BACKEND_API_URL`.
- The three routes above accept **only** the shared secret. A user bearer token is rejected.
- AI Backend responses are raw JSON, never `{ success, data }`.
- Fields with no value are omitted from responses, not sent as `null`.

## 3. Status codes returned by the AI Backend

| Status | When | Main Backend should |
| --- | --- | --- |
| `200` | Valid raw JSON response | Store it |
| `401` | `x-ai-actions-secret` missing, or the AI Backend has no secret configured | Treat as permanent until configuration is fixed |
| `403` | `x-ai-actions-secret` does not match | Treat as permanent until configuration is fixed |
| `422` | Request body does not match the contract, or refine cannot recover `actionId` | Treat as permanent |
| `502` | The LLM call failed or returned no structured result | Retry |
| `503` | Agent catalog could not be synchronized, or it has no ACTIVE agent | Retry |
| `500` | Unexpected error | Retry |

Error bodies use FastAPI's shape, not the Main Backend envelope:

```json
{ "detail": "Could not synchronize the agent catalog: ..." }
```

For `422` validation errors, `detail` is an array of `{ loc, msg, type }` objects.

**Timeout.** Analysis of a long transcript can take longer than the Main Backend's
30-second default. A retry after a timeout is safe (see section 4.6), but raising
the Main Backend AI HTTP timeout to 90-120 seconds avoids wasted attempts.

## 4. `POST /api/v1/ai/jobs/analyze-source`

### 4.1 Request

The worker's existing request is accepted unchanged.

```json
{
  "schemaVersion": "1.0",
  "jobId": "source-google_meet-6aa8cd0bfbd336c941c82f89",
  "idempotencyKey": "source-google_meet-6aa8cd0bfbd336c941c82f89",
  "organizationId": "6a7d637faaab59e0624cde06",
  "source": { "type": "GOOGLE_MEET", "id": "6aa8cd0bfbd336c941c82f89" },
  "context": {
    "organizationId": "6a7d637faaab59e0624cde06",
    "source": { "type": "GOOGLE_MEET", "id": "6aa8cd0bfbd336c941c82f89" },
    "occurredAt": "2026-09-15T04:47:47.087Z",
    "meeting": { "platform": "GOOGLE_MEET", "participants": ["Business"], "transcriptAvailable": true },
    "transcript": { "text": "...", "segments": [], "wordCount": 101, "languageCode": "auto" },
    "organization": { "organizationId": "6a7d637faaab59e0624cde06", "name": "Example Business", "timezone": "UTC" },
    "requester": { "userId": "6a7d637faaab59e0624cde08", "name": "Example Owner" },
    "effectiveTimezone": "UTC"
  },
  "generatedAt": "2026-09-15T04:48:22.573Z"
}
```

| Field | Required | Notes |
| --- | --- | --- |
| `jobId` | yes | 1..200 chars. Echoed as `requestId`. |
| `organizationId` | yes | 1..200 chars |
| `source.type` | yes | `GOOGLE_MEET`, `ZOOM_MEETING`, `CALL_TRANSCRIPT`, `CALL_AUDIO`, `USER_MESSAGE` |
| `source.id` | yes | 1..200 chars, treated as opaque |
| `idempotencyKey` | no | Falls back to `jobId` for idempotency |
| `context` | yes | Object. Unknown keys are accepted. |
| `context.occurredAt` | recommended | Reference instant for relative dates ("tomorrow") and for rejecting meeting times that have already passed. `generatedAt` is used if absent. |
| `context.effectiveTimezone` | recommended | IANA name. Used when the source states no timezone. |
| `context.transcript.text` | meeting/call sources | May be empty (see 4.5). `segments[].text` with `speaker` is used when `text` is empty. |
| `context.meeting.participants` | no | Strings, or `{ "name", "email" }` objects. A participant email lets a named invitee go straight into `invitees` without a question. |
| `context.call` | no | Accepted; provider IDs are not used for analysis. |

For `USER_MESSAGE`, no `transcript` is required. These fields are read:

| Field | Use |
| --- | --- |
| `context.message.content` | The message that is analyzed |
| `context.conversation.history[]` | `content`, `senderType`, `createdAt`, `processingStatus` (last 20, sorted by `createdAt`) to resolve references |
| `context.attachments[]` | `fileName`/`originalName`/`name`, `mimeType`, and text from `extractedText`/`text`/`transcription`/`transcript`/`content` (8,000 chars each). `downloadUrl` is **never** fetched, stored, or sent to the LLM. |
| `context.pendingProposals[]` | `proposalId`, `actionType`, `status`, `payload.title`, `clarificationQuestions[].question`, so an existing proposal is not proposed again |

### 4.2 Response

This is the response for the captured Google Meet request: one ready task, and one
meeting that still needs a time and Hassan's email.

```json
{
  "requestId": "source-google_meet-6aa8cd0bfbd336c941c82f89",
  "source": { "type": "GOOGLE_MEET", "id": "6aa8cd0bfbd336c941c82f89" },
  "actions": [
    {
      "actionId": "task-001",
      "actionType": "CREATE_TASK",
      "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
      "payload": {
        "title": "Send the project quotation",
        "description": "Prepare and send the quotation discussed in the meeting.",
        "priority": "HIGH",
        "tags": ["quotation", "follow-up"]
      },
      "confidence": 0.92,
      "evidence": [{ "text": "First of all, send the quotation." }],
      "clarificationQuestions": []
    },
    {
      "actionId": "meeting-001",
      "actionType": "SCHEDULE_MEETING",
      "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
      "payload": {
        "platform": "GOOGLE_MEET",
        "title": "Project discussion with Hassan",
        "agenda": "Discuss the project timeline, pricing, scope, and quotation.",
        "durationMinutes": 60,
        "timezone": "UTC",
        "sendBot": true
      },
      "confidence": 0.86,
      "evidence": [{ "text": "Meeting September 16th with Hassan." }],
      "clarificationQuestions": [
        {
          "id": "meeting-start-time",
          "field": "startsAt",
          "question": "What time on September 16, 2026 should the meeting start?",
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
    "summary": {
      "text_summary": "The speaker asked for the project quotation first and planned a follow-up meeting with Hassan.",
      "bullet_point": [
        "The project quotation is the first priority.",
        "The customer asked for the quotation to be sent before the meeting.",
        "A follow-up project meeting with Hassan is planned for September 16."
      ]
    },
    "overallConfidence": 0.89,
    "sentimentAnalysis": { "score": { "positive": 35.0, "neutral": 60.0, "negative": 5.0 } },
    "customerIntelligence": { "healthScore": 78.0, "riskLevel": "LOW" },
    "patternDetection": { "followUpRequests": 90.0 },
    "classifiedSegments": [
      {
        "id": "segment-001",
        "category": "ACTION_ITEM",
        "text": "First of all, send the quotation.",
        "speaker": "Business",
        "confidence": 0.94
      }
    ]
  }
}
```

### 4.3 Response guarantees

| Field | Guarantee |
| --- | --- |
| `requestId` | Exactly the request `jobId` |
| `source` | Exactly the request `source` (`type`, `id` only) |
| `actions` | Always present; `[]` when nothing actionable was found |
| `actions[].actionId` | `task-NNN` or `meeting-NNN`, numbered per type in response order; unique; max 128 chars |
| `actions[].actionType` | `CREATE_TASK` or `SCHEDULE_MEETING` only. Email and CRM work is either a concrete `CREATE_TASK` ("send the quotation") or appears only in `analysis.summary`. |
| `actions[].proposedByAgent` | An ACTIVE, non-stale agent from the synchronized catalog: `{ id, name, type }` |
| `actions[].payload` | Only the whitelisted fields in section 7 |
| `actions[].confidence` | Number `0..1` |
| `actions[].evidence` | `[{ "text" }]`, at most 10 items, text max 5,000 chars; may be `[]` |
| `actions[].clarificationQuestions` | Always present; `[]` when the payload is complete; at most 10; unique `id` |
| `analysis` | Always present |
| `analysis.summary` | `{ "text_summary": string, "bullet_point": string[] }`; `text_summary` max 2,000 chars; `bullet_point` at most 15 items, each max 500 chars, may be `[]`; omitted when empty |
| `analysis.overallConfidence` | `0..1`; the mean action confidence when the model gives none and actions exist; omitted otherwise |
| `analysis.sentimentAnalysis.score` | Three numbers `0..100` whose sum is 100 within 0.01 (normalized by the AI Backend) |
| `analysis.customerIntelligence` | `healthScore` `0..100`; `riskLevel` one of `LOW`, `MEDIUM`, `HIGH`, `CRITICAL` |
| `analysis.patternDetection` | Object, possibly `{}`. Keys: `valueProposition`, `pricingObjection`, `budgetApproval`, `marketTrends`, `followUpRequests`, each `0..100`. An omitted key means "not evaluated". |
| `analysis.classifiedSegments` | At most 500; `id` is `segment-NNN`; `category` is `OBJECTION`, `COMMITMENT`, or `ACTION_ITEM`; `endTimeSeconds` is omitted if it would precede `startTimeSeconds` |

The response never contains `job_id`, `submitted_proposals`, `backend_result`, or
`analysis.tasks`.

### 4.4 Clarification questions produced by analyze

| `id` | `field` | `inputType` | When |
| --- | --- | --- | --- |
| `meeting-start-time` | `startsAt` | `datetime` | No date; a date without a time; a date and time with no known timezone; or a start at or before `occurredAt` |
| `meeting-platform` | `platform` | `choice` | The source is not a Zoom/Google Meet source and names no platform (for example a call or a chat message) |
| `invitee-email-<name-slug>` | `invitees` | `email` | A named invitee whose email is neither in the source nor in `context.meeting.participants` |
| `task-due-date` | `dueDate` | `datetime` | A task due date is known but no timezone is available |

Question text includes the known date, so the answer can be a time alone ("3 PM").

### 4.5 Behavior the Main Backend should know

- **Timezone precedence** for each action: a timezone the source states for that
  time, then `context.effectiveTimezone`, then `context.requester.timezone`, then
  `context.organization.timezone`. Invalid IANA names are ignored. There is no
  hard-coded default.
- **UTC math is deterministic.** The LLM returns local date, local time, and a
  stated timezone as separate pieces; the AI Backend converts them. `startsAt` and
  `dueDate` are always sent as UTC with milliseconds, for example
  `2026-09-16T09:00:00.000Z`.
- **Meeting time is never guessed.** A date without a time produces a question,
  never midnight.
- **Task due date without a time** is the end of that local day:
  "due tomorrow" in `Asia/Dhaka` on 2026-09-16 becomes `2026-09-16T17:59:59.000Z`.
- **Meeting defaults:** `sendBot: true`. `durationMinutes: 30` when the source
  states no duration. `platform` is `GOOGLE_MEET` for `GOOGLE_MEET` sources and
  `ZOOM` for `ZOOM_MEETING` sources unless the source says otherwise.
- **`invitees`** holds trimmed, lowercased, unique, valid emails only. It is
  omitted when empty.
- **Task defaults:** `priority: "MEDIUM"` when the source gives no priority.
  `assignedToUserId` and `stakeholderIds` are never produced by analysis.
- **Empty source.** A meeting or call with empty transcript text, or a message
  with no text and no attachment text, returns `actions: []` without calling the
  LLM. `analysis` is then
  `{ summary: { text_summary: "The source contained no analyzable content.", bullet_point: [] }, sentiment 0/100/0, healthScore 50, riskLevel "LOW", patternDetection {}, classifiedSegments [] }`.
- **Summary format.** `analysis.summary` is an object: `text_summary` is a short
  plain-prose overview (2 to 4 sentences), and `bullet_point` is the list of
  organized points shown underneath it - important information first, then
  decisions, customer requests, and next steps (usually 3 to 8, up to 15). Each
  point is plain text with no leading `- ` or number. To display it, render
  `text_summary` as a paragraph and `bullet_point` as a list.
- **User messages.** Only requests in the latest message are proposed, plus any
  earlier user messages that `processingStatus` shows were not processed. Nothing
  already in `pendingProposals` is proposed again. A message that only answers an
  open clarification question produces no new action.

### 4.6 Idempotency

- The first `200` response for `organizationId + (idempotencyKey or jobId)` is
  stored on disk and replayed unchanged, including after an AI Backend restart.
  Default retention is 7 days and 1,000 entries (`ANALYSIS_CACHE_TTL_SECONDS`,
  `ANALYSIS_CACHE_MAX_ENTRIES`).
- Concurrent requests with the same key are serialized. A retry that arrives while
  the first attempt is still running waits and then receives the same body.
- Error responses are never cached, so a `502` or `503` retry runs a fresh analysis.
- Agent choice is deterministic: the requested agent type, then
  `CHIEF_OF_STAFF`, then `OPERATIONS`, then any ACTIVE agent; ties go to the
  lowest agent id.
- Limitation: the cache is a local JSON file, correct for a single AI Backend
  instance. Running several replicas requires a shared store.

## 5. `POST /api/v1/ai/actions/refine`

### 5.1 Request

```json
{
  "requestId": "source-google_meet-6aa8cd0bfbd336c941c82f89",
  "proposal": {
    "id": "66dd9bdfa847ea856c7b41d2",
    "schemaVersion": "1.0",
    "proposalId": "source-google_meet-6aa8cd0bfbd336c941c82f89:meeting-001",
    "requestId": "source-google_meet-6aa8cd0bfbd336c941c82f89",
    "actionType": "SCHEDULE_MEETING",
    "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
    "source": { "type": "GOOGLE_MEET", "id": "6aa8cd0bfbd336c941c82f89" },
    "payload": {
      "platform": "GOOGLE_MEET",
      "title": "Project discussion with Hassan",
      "timezone": "UTC",
      "durationMinutes": 60,
      "sendBot": true
    },
    "evidence": [{ "text": "Meeting September 16th with Hassan." }],
    "clarificationQuestions": [
      { "id": "meeting-start-time", "field": "startsAt", "question": "What time on September 16, 2026 should the meeting start?", "inputType": "datetime", "required": true },
      { "id": "invitee-email-hassan", "field": "invitees", "question": "What email address should be used to invite Hassan?", "inputType": "email", "required": true }
    ],
    "clarificationAnswers": { "meeting-start-time": "2026-09-16 at 3:00 PM Asia/Dhaka" },
    "revision": 1,
    "status": "ANALYZING"
  },
  "clarification": { "questionId": "meeting-start-time", "answer": "2026-09-16 at 3:00 PM Asia/Dhaka" }
}
```

| Field | Required | Notes |
| --- | --- | --- |
| `requestId` | yes | 1..200 chars |
| `proposal.proposalId` | yes | Must be `requestId + ":" + actionId`. The AI Backend removes that exact prefix; a colon inside `actionId` is preserved. `422` if the prefix does not match. |
| `proposal.actionType` | yes | `CREATE_TASK` or `SCHEDULE_MEETING` |
| `proposal.proposedByAgent` | yes | `{ id, name, type }`; `type` may be any allowed catalog type, including `CHIEF_OF_STAFF` |
| `proposal.payload` | yes | The current stored payload |
| `proposal.clarificationQuestions` | yes | **All** questions from the proposal, answered and unanswered. `inputType` is free text, max 32 chars (for example `email`). |
| `proposal.clarificationAnswers` | yes | Every answer so far, keyed by question id |
| `proposal.evidence` | no | Echoed back unchanged when sent |
| `clarification.questionId` | yes | Max 128 chars |
| `clarification.answer` | yes | Max 2,000 chars |

Other proposal fields (`id`, `source`, `revision`, `status`, and so on) are accepted
and ignored.

### 5.2 Response after answering only the time

```json
{
  "action": {
    "actionId": "meeting-001",
    "actionType": "SCHEDULE_MEETING",
    "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
    "payload": {
      "platform": "GOOGLE_MEET",
      "title": "Project discussion with Hassan",
      "startsAt": "2026-09-16T09:00:00.000Z",
      "durationMinutes": 60,
      "timezone": "Asia/Dhaka",
      "sendBot": true
    },
    "confidence": 0.6,
    "evidence": [{ "text": "Meeting September 16th with Hassan." }],
    "clarificationQuestions": [
      { "id": "invitee-email-hassan", "field": "invitees", "question": "What email address should be used to invite Hassan?", "inputType": "email", "required": true }
    ]
  }
}
```

### 5.3 Response after the email is answered

Request change: `clarificationAnswers` also contains
`"invitee-email-hassan": "hassan@example.com"`, `payload` contains the `startsAt`
and `timezone` from 5.2, and `clarification` is
`{ "questionId": "invitee-email-hassan", "answer": "hassan@example.com" }`.

```json
{
  "action": {
    "actionId": "meeting-001",
    "actionType": "SCHEDULE_MEETING",
    "proposedByAgent": { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "type": "OPERATIONS" },
    "payload": {
      "platform": "GOOGLE_MEET",
      "title": "Project discussion with Hassan",
      "startsAt": "2026-09-16T09:00:00.000Z",
      "durationMinutes": 60,
      "timezone": "Asia/Dhaka",
      "invitees": ["hassan@example.com"],
      "sendBot": true
    },
    "confidence": 0.9,
    "evidence": [{ "text": "Meeting September 16th with Hassan." }],
    "clarificationQuestions": []
  }
}
```

### 5.4 Refinement guarantees

- Exactly one top-level `action`.
- `actionId`, `actionType`, and the whole `proposedByAgent` object are echoed
  unchanged. The agent is never reassigned, even if it is now disabled or absent
  from the catalog.
- `payload` is the complete revised payload, passed through the section 7
  whitelist; it is not a merge patch.
- Only fields that an answered question asked about can change. A value the LLM
  suggests for any other field is discarded.
- Every question whose `id` has no entry in `clarificationAnswers` (after adding
  `clarification`) is returned again.
- An answered question whose field is still unresolved is returned again with the
  same `id`, so the next answer overwrites the previous one.
- `clarificationQuestions: []` means every required field is present:
  `title` for tasks; `platform`, `title`, `startsAt`, and `timezone` for meetings.
  If a required field is missing and no question covers it, a `missing-<field>`
  question is added.
- A `startsAt` at or before the current time is removed and asked for again,
  because execution would fail.
- The AI Backend does not track `revision`; Main Backend increments it.

Answers resolved without an LLM call:

| Question `field` | Answer form |
| --- | --- |
| `startsAt`, `dueDate` | An absolute ISO-8601 instant with `Z` or an offset, for example `2026-09-16T15:00:00+06:00` |
| `invitees` | Any text containing email addresses; all found emails are added |
| `platform` | Text containing "zoom", "meet", or "google" |
| `timezone` | A valid IANA name |

Anything else ("3 PM", "next Tuesday at 10 in Dhaka") uses the LLM to extract local
pieces, and the AI Backend computes the instant. For a meeting, the timezone is the
one stated in the answer or question, otherwise the payload's `timezone`.

## 6. `POST /api/v1/ai/agents/events`

### 6.1 Request

```json
{
  "schemaVersion": "1.0",
  "eventId": "agent-66cc9bdfa847ea856c7b41a1-v4",
  "eventType": "AGENT_DISABLED",
  "agent": {
    "id": "66cc9bdfa847ea856c7b41a1",
    "name": "Layla",
    "imageUrl": "https://cdn.example.com/agents/layla.png",
    "type": "OPERATIONS",
    "status": "DISABLED",
    "version": 4
  },
  "occurredAt": "2026-09-15T08:05:00.000Z"
}
```

| Field | Required | Notes |
| --- | --- | --- |
| `eventId` | yes | 1..200 chars; idempotency key |
| `eventType` | yes | `AGENT_UPSERTED`, `AGENT_DISABLED`, `AGENT_ACTIVATED` |
| `agent.id` | yes | Main Backend agent id |
| `agent.name` | yes | 1..200 chars |
| `agent.type` | yes | `SALES`, `OPERATIONS`, `SUPPORT`, `MARKETING`, `STRATEGY`, `CHIEF_OF_STAFF`, `DESIGN`, `CUSTOM` |
| `agent.status` | for `AGENT_UPSERTED` | `ACTIVE` or `DISABLED`. If omitted, `AGENT_DISABLED` implies `DISABLED` and `AGENT_ACTIVATED` implies `ACTIVE`; omitted on `AGENT_UPSERTED` returns `422`. |
| `agent.version` | yes | Integer `>= 0` |
| `agent.imageUrl`, `occurredAt`, `organizationId` | no | `organizationId` is not required; agents are one global catalog |

### 6.2 Response

```json
{ "eventId": "agent-66cc9bdfa847ea856c7b41a1-v4", "accepted": true }
```

A repeated `eventId`, or a `version` not higher than the stored one, is a no-op that
still returns `200` with `accepted: true` and the same `eventId`.

## 7. Payload whitelist applied to every action

Fields that are wrong type or out of range are dropped, never corrected by guessing.

### `CREATE_TASK`

| Field | Rule |
| --- | --- |
| `title` | Trimmed, 1..200 chars (required) |
| `description` | Max 10,000 chars |
| `assignedToUserId` | 24-hex MongoDB id only |
| `department` | `SALES`, `FINANCE`, `OPERATIONS`, `SUPPORT`, `DESIGN`, `MARKETING`, `OTHER` |
| `priority` | `LOW`, `MEDIUM`, `HIGH` |
| `dueDate` | Strict ISO-8601 instant, sent as UTC `Z` |
| `estimatedDurationMinutes` | Integer `0..525600` |
| `stakeholderIds` | Unique strings, max 100 items |
| `dependencies` | Max 100 `{ title: 1..200, isComplete? }` |
| `requiredAttachments` | Max 100 `{ name: 1..200, isComplete? }` |
| `reminder` | `{ enabled?: boolean, minutesBeforeDue?: 0..40320 }` |
| `subtasks` | Max 100 `{ title: 1..200, isComplete?, dueDate? }` |
| `tags` | Unique, max 50 items, max 50 chars each |

### `SCHEDULE_MEETING`

| Field | Rule |
| --- | --- |
| `platform` | `ZOOM` or `GOOGLE_MEET` |
| `title` | Trimmed, 1..200 chars |
| `agenda` | Max 2,000 chars |
| `startsAt` | Strict ISO-8601 instant, sent as UTC `Z` |
| `durationMinutes` | Integer `1..1440` |
| `timezone` | Valid IANA name, max 100 chars |
| `invitees` | Trimmed, lowercased, unique valid emails, max 100 |
| `reminderMinutesBeforeStart` | Integer `0..40320` |
| `sendBot` | Boolean |
| `botName` | Max 100 chars |

`status`, `attachments`, `aiAssistance`, `idempotencyKey`, and `metadata` are never sent.

## 8. Agent catalog: AI Backend -> Main Backend

```http
GET {BACKEND_API_URL}/api/v1/ai-internal/agents?limit=100&cursor=<opaque>
x-ai-actions-secret: <shared secret>
```

Expected response:

```json
{
  "success": true,
  "data": {
    "items": [
      { "id": "66cc9bdfa847ea856c7b41a1", "name": "Layla", "imageUrl": "https://cdn.example.com/agents/layla.png", "type": "OPERATIONS", "status": "ACTIVE", "version": 3, "updatedAt": "2026-09-15T08:00:00.000Z" }
    ],
    "nextCursor": null
  }
}
```

How the AI Backend uses it:

- Reads `data.items`, follows `data.nextCursor` until it is `null`, with `limit`
  clamped to `1..100`.
- Runs at startup, every 15 minutes (`AGENT_CATALOG_RECONCILE_INTERVAL_SECONDS`),
  and inline before an analysis when the catalog was never reconciled or has no
  ACTIVE agent.
- Applies a row only if its `version` is higher than the stored one.
- After a **complete** read, an agent absent from the listing is marked stale and
  excluded from new proposals until it appears again. An agent updated by an event
  after the read started is not marked stale. A failed or partial read changes
  nothing.
- Persists the catalog to disk (`AGENT_CATALOG_STORE_PATH`). After a restart, a
  catalog from an earlier complete read is used immediately while a new read runs.
- Any failure while no usable catalog exists makes analyze-source return `503`.

## 9. Checklist mapped to the contract's acceptance tests

| # | Acceptance test | AI Backend status |
| --- | --- | --- |
| 1 | Catalog bootstrap reads every page from `data.items`, persists, routes only to active agents | Implemented and tested |
| 2 | Agent events idempotent by event/version, acknowledge exact `eventId` | Implemented and tested |
| 3 | Analyze echoes `jobId` and `source` | Implemented and tested |
| 4 | No-action source returns valid `analysis` | Implemented and tested |
| 5 | Multiple distinct task/meeting actions | Implemented and tested |
| 6 | Same request returns stable action IDs and content | Implemented and tested (response replay) |
| 7 | Complete `CREATE_TASK` becomes `PENDING` | AI side: complete payload with `clarificationQuestions: []` |
| 8 | Missing meeting time becomes `NEEDS_CLARIFICATION` without `startsAt` | Implemented and tested |
| 9 | Named invitee without email produces a question | Implemented and tested |
| 10 | Refinement preserves `actionId`, `actionType`, agent snapshot | Implemented and tested |
| 11 | Partial refinement retains every unanswered question | Implemented and tested |
| 12 | Final refinement returns whole valid payload | Implemented and tested |
| 13 | `3:00 PM Asia/Dhaka` resolves to `09:00Z` the same date | Implemented and tested (analyze and refine) |
| 14 | Approval creates exactly one Task or Meeting | Main Backend only |
| 15 | `503` retried; invalid success body is permanent | AI side returns `503` for catalog failures and `502` for LLM failures |

## 10. Other AI Backend routes (not part of this contract)

These exist but the Main Backend integration does not call them. They accept either
the shared secret or a user bearer token:
`POST /api/v1/ai/agents/{agent_id}/heartbeat`, `POST /api/v1/ai/jobs/{job_id}/events`.
Executive briefings use `POST /api/v1/ai/briefings/generate`, which has its own
contract (see `AI_SERVICE_ROUTES_API.md`).
`POST /api/v1/ai/actions/execution-results` accepts the shared secret and only
acknowledges receipt.
