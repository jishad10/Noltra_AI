# AI Chat API — `POST /api/v1/ai/chat`

The **one** chat API of the AI Backend. Main Backend calls it for every
organizer message in **Ask Laura**. One model execution gives:

- live progress and streamed answer text (SSE), or one JSON response;
- PDF, DOCX and image understanding (multipart uploads);
- conversation history and pending-draft awareness;
- real customer, calendar and connected-CRM lookups;
- clarification questions;
- task, meeting and CRM-record-update proposals;
- one final structured `AiChatTurnResponse`.

`POST /api/v1/chat` and `POST /api/v1/ai/chief-of-staff/reply` were removed;
this route replaces both.

Customer and calendar behaviour (CRM matches, confirmation, free slots,
clashes) is detailed in [CHAT_CRM_CALENDAR_LOOKUPS.md](CHAT_CRM_CALENDAR_LOOKUPS.md).

## 1. Authentication

```http
x-ai-actions-secret: <shared-service-secret>
```

Compared in constant time. Customer, calendar and CRM reads always use the
service secret and the request's `requester.userId` — never an id from model
output.

Main Backend's streaming client also forwards the organizer's own token:

```http
Authorization: Bearer <organizer access token>
```

It is optional and is used for one thing only: reading the organizer's
dashboards (ROI, tasks, AI workforce, CRM revenue — §4C) through Main Backend's
existing organizer routes, as that organizer, during that turn. Before it is
used it is verified with `JWT_ACCESS_SECRET` (Main Backend's signing secret) to
be an unexpired `access` token issued to this turn's `requester.userId` in this
`organizationId`; any other token is ignored. It is never stored, never logged,
never sent to the model, and not part of the idempotency fingerprint (§5).
Without it the dashboard lookups are simply off, and Laura says those numbers
are in the Noltra dashboards instead of guessing.

## 2. Request

### JSON

`Content-Type: application/json`, body = `AiChatTurnRequest`:

```ts
type AiChatTurnRequest = {
  schemaVersion: "1.0";
  turnId: string;
  idempotencyKey: string;
  organizationId: string;
  requester: { userId: string; name: string };     // required; name may be ""
  conversation: { id: string; title: string; selectedAgent: AgentIdentity };
  message: ChatMessage & { senderType: "USER" };
  recentMessages: ChatMessage[];                     // chronological
  historyPage: { included: number; hasOlder: boolean; olderMessagesCursor: string | null; olderMessagesPath?: string };
  pendingDrafts: Array<{
    id: string;
    kind: "TASK" | "MEETING" | "CRM_RECORD_UPDATE";
    status: "NEEDS_CLARIFICATION" | "READY";
    revision: number;
    payload: Record<string, unknown>;
    questions?: ClarificationQuestion[];             // echo them unchanged
  }>;
  context: { effectiveTimezone: string; language: string; currentTime: string };
};
```

### Multipart (with files)

`Content-Type: multipart/form-data`. The same request, one form field per
top-level property:

- `schemaVersion`, `turnId`, `idempotencyKey`, `organizationId`: plain strings;
- `requester`, `conversation`, `message`, `recentMessages`, `historyPage`,
  `pendingDrafts`, `context`: JSON-encoded strings;
- files: repeated `files` parts.

The form is turned back into the exact `AiChatTurnRequest` before validation.

| File rule | Limit |
|---|---|
| Count | at most 5 |
| Size | at most 20 MB combined; an image at most 50 megapixels |
| Types | PDF, DOCX, PNG, JPEG, WEBP, GIF — detected from the bytes, not the name |
| Rejected | empty, damaged, password-protected, unsupported, over-count, oversized |
| `Content-Length` | required on a multipart request (`411` without it), so an oversized upload is refused before it is read |

Every file is checked before the stream starts: PDFs and DOCX files are parsed,
and images are fully decoded, so a damaged file is a `422` JSON error rather than
a failure halfway through the stream.

Document text is extracted with a bounded length (50,000 characters per file);
a scanned PDF without text and images go to the vision model. The files are
sent with the current message in the **same** model turn. Files are temporary:
nothing is stored and nothing is logged.

## 3. Response

| `Accept` header | Response |
|---|---|
| `text/event-stream` | SSE stream ending in one `result` or `error` event |
| anything else | the raw JSON `AiChatTurnResponse` |

### SSE

Headers: `Content-Type: text/event-stream; charset=utf-8`,
`Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`.

| Event | Data | Meaning |
|---|---|---|
| `activity` | `{stage, agent, agent_display_name, message, tool?, success?}` | Progress. `stage`: `planning`, `tool_started`, `tool_finished`, `agent_finished`, `reviewing`. One agent answers each turn, so `delegating` is never sent. Never prompts, arguments or private data. |
| `text_delta` | `{text}` | The reply **while the model is still writing it**, as plain text. Temporary: the final `reply.content` (HTML) replaces it. |
| `text_reset` | `{}` | Discard the streamed text so far. Sent when the model's draft is not used (it looks something up first) or when the final reply differs from what was streamed. |
| `: ping` | (comment) | Sent whenever 15 seconds pass without another event. |
| `result` | the complete `AiChatTurnResponse` | Exactly one, on success. Last event. |
| `error` | `{code, message, retryable, detail}` | Exactly one, on failure after the stream started. Last event. `detail` repeats `message`. |

The text a client shows when `result` arrives - every `text_delta` since the
last `text_reset` - is always exactly `reply.content`: if the final reply
continues the live text, only the rest is sent; otherwise a `text_reset` comes
first, then the final reply. A replayed turn sends the stored reply.

A turn emits progress such as:

```text
event: activity
data: {"stage":"planning","agent":"chief_of_staff","agent_display_name":"Laura","message":"Reading your message"}

event: text_delta
data: {"text":"I found kongkon"}

event: text_delta
data: {"text":" (kongkon@gmail.com) in "}

event: activity
data: {"stage":"agent_finished","agent":"chief_of_staff","agent_display_name":"Laura","message":"Finished reading your request"}

event: activity
data: {"stage":"tool_started","agent":"chief_of_staff","agent_display_name":"Laura","message":"Checking your CRM and calendar","tool":"context_check"}

event: activity
data: {"stage":"tool_finished","agent":"chief_of_staff","agent_display_name":"Laura","message":"Checking your CRM and calendar","tool":"context_check","success":true}

event: activity
data: {"stage":"reviewing","agent":"chief_of_staff","agent_display_name":"Laura","message":"Preparing the reply"}

event: text_delta
data: {"text":"your CRM. Is this the person you mean?"}

event: result
data: {"schemaVersion":"1.0","turnId":"...","conversationId":"...","inReplyToMessageId":"...","reply":{...},"result":{...}}
```

A client that disconnects cancels the model and lookup work; nothing partial
is stored.

### `reply.content` is HTML

`reply.content` is a small HTML fragment so the frontend can show paragraphs,
lists and bold text. Every other field is unchanged.

- Only these tags are ever produced: `<p>`, `<br>`, `<ul>`, `<ol>`, `<li>`,
  `<strong>`. There are no attributes, links, styles or scripts.
- The text inside is always escaped first, so nothing a customer record, a file
  or the model wrote can turn into markup.
- Example: `<p>To prepare the meeting proposal, I need a few details:</p><ul><li>What time should it start?</li><li>Zoom or Google Meet?</li></ul>`
- Render it as HTML (in React, `dangerouslySetInnerHTML` after an allow-list
  sanitizer such as DOMPurify with the tags above). For one-line previews,
  strip the tags.
- Streamed `text_delta` fragments are plain text; when `result` arrives,
  replace the streamed preview with the HTML `reply.content`.
- Earlier HTML replies sent back in `recentMessages` are read as plain text.
- `CHAT_REPLY_FORMAT=text` switches back to plain text.

### `AiChatTurnResponse`

```ts
type AiChatTurnResponse = {
  schemaVersion: "1.0";
  turnId: string;                 // = request.turnId
  conversationId: string;         // = request.conversation.id
  inReplyToMessageId: string;     // = request.message.id
  reply: { id: string; content: string; agent: AgentIdentity };  // content = HTML fragment (see below); agent = selectedAgent, exactly
  result:
    | { type: "MESSAGE" }
    | { type: "CLARIFICATION"; draft: { id; kind: "TASK" | "MEETING" | "CRM_RECORD_UPDATE"; payload }; questions: ClarificationQuestion[] }
    | { type: "TASK_PROPOSAL"; draftId: string; proposal: TaskPayload }
    | { type: "MEETING_PROPOSAL"; draftId: string; proposal: MeetingPayload }
    | { type: "CRM_RECORD_UPDATE_PROPOSAL"; draftId: string; proposal: CrmRecordUpdatePayload };
  results?: Array<AiChatTurnResponse["result"]>;  // every draft of a turn that prepared several; result === results[0]; absent for one (§4D)
};
```

Limits that match Main Backend's validator: at most **10** questions per
clarification and **20** options per question.

The reply never says a task, meeting or CRM change was created, sent or
executed — only that a proposal is ready for review.

## 4. Proposals

### Task / meeting

Unchanged fields, plus an optional `customerId`:

- the exact Main Backend customer id from the organizer-confirmed CRM match
  (a 24-character id) — never an email, name, provider id or a guess;
- kept across clarification turns (it is also on `CLARIFICATION` draft payloads);
- omitted when no existing Main Backend customer was confirmed — an ordinary
  task without a customer is never blocked;
- sent by default. Main Backend checks it against the organization and maps it
  to the task/meeting `contactIds`. `CHAT_EMIT_CUSTOMER_ID=false` switches it
  off for an older Main Backend that rejects unknown payload fields.

### `CRM_RECORD_UPDATE_PROPOSAL`

```json
{
  "type": "CRM_RECORD_UPDATE_PROPOSAL",
  "draftId": "chat-draft-crm-6ad98d2badd382b9eb0fe947",
  "proposal": {
    "provider": "HUBSPOT",
    "objectType": "deals",
    "externalId": "d-77",
    "properties": { "amount": 1250, "dealstage": "closedwon" },
    "expectedProviderUpdatedAt": "2026-11-12T08:00:00.000Z"
  }
}
```

Before this is returned, the AI Backend re-reads from Main Backend:

1. the object schema (`.../crm/{provider}/objects/{objectType}/schema`) — every
   property must exist and be writable; values are converted to the field's
   type, and option fields to one of their real option **values** (an option
   label such as "Closed Won" becomes `closedwon`);
2. the record (`.../records?externalId=...`) — it must exist; properties it
   already has are dropped, so only changes are proposed;
   `expectedProviderUpdatedAt` is the record's `providerUpdatedAt`.

| Situation | Result |
|---|---|
| Record, object or provider unknown | `CLARIFICATION` (`externalId` / `objectType` / `provider`) |
| Unknown or read-only field | `CLARIFICATION` asking which field |
| Invalid option | `CLARIFICATION` with the real options as choices |
| No permission to read the object (403) | `MESSAGE` explaining it |
| Record or schema can't be read | `MESSAGE` — no unverified proposal |
| Nothing would change | `MESSAGE` |

The AI Backend never calls HubSpot or Salesforce and never executes the
update. Main Backend validates, the organizer approves, Main Backend executes.

## 4A. Dates, times and conversation memory

- Relative dates ("next Friday", "in 3 days", "the Saturday after next", "the
  25th", "tonight at 9") are read from a five-week calendar the model is given,
  built from `context.currentTime` in `context.effectiveTimezone`; the model
  never counts days itself. A vague time ("Saturday night", "tomorrow
  morning") keeps the date and asks for the exact time.
- A draft stores only a complete `startsAt` / `dueDate`. A date given without
  a time - or a time without a date - is remembered in the id of the question
  that asks for the rest, for example `meeting-start-time--on-2026-11-16`,
  `task-due-date--at-15-00`, `meeting-start-conflict--on-2026-11-16`. Main
  Backend stores questions unchanged with the draft and sends them back in
  `pendingDrafts`, so the next turn completes the same date even when the
  organizer's answer does not repeat it ("at 3 pm"). Question ids stay within
  Main Backend's 128-character limit.
- Changing only the date of a complete draft keeps its time ("move it to
  Friday"), and changing only the time keeps its date.
- "I couldn't find X in your CRM" is said once per conversation, not on every
  later turn.

## 4B. Long-term business memory

Main Backend stores the memory and the owner reviews it; see Main Backend's
`docs/BUSINESS_MEMORY.md`. On every turn with `requester.userId` the AI Backend:

1. **Recalls** owner-approved (`ACTIVE`) memories from
   `GET /api/v1/ai-internal/organizations/{org}/business-memory`, scoped to the
   customers on the pending drafts and matched against the message, plus the
   company's goals and targets. They are shown to the model as background data
   (an activity `tool_started` / `tool_finished` with `tool: "business_memory"`).
   A failed recall is an empty one, never a failed turn.
2. Offers the read-only lookup `recall_business_memory(query)` for questions
   such as "what did I promise Kongkon?".
3. **Proposes** up to 3 durable facts the organizer stated in this message
   (customers, preferences, meetings, commitments, responsibilities, goals,
   financial targets, decisions, open items) as an optional top-level
   `memories` array:

```json
"memories": [
  { "kind": "COMMITMENT", "content": "Send Kongkon the revised pricing by 2026-11-20.",
    "contactIds": ["6af40fef9ff07abe4d79f244"], "dueOn": "2026-11-20" }
]
```

- `contactIds` only ever holds a Main Backend customer id the organizer
  confirmed (a confirmed CRM match or a pending draft's `customerId`).
- Facts already in the recalled memory are not proposed again; Main Backend
  also deduplicates per organization.
- Greetings, questions, requests to Laura and file contents are not remembered,
  and a person given a responsibility is treated as a team member, not a
  customer to search for.
- Laura never says she has saved or remembered anything: the owner approves
  each memory before it is used.
- Memories are part of the stored turn, so a replay returns the same ones.
- Without Main Backend context (no `requester` scope), nothing is recalled or
  proposed.

## 4C. General conversation and business data

Not every message is a task. Laura is prompted as a business partner first:
greetings, questions about the business, advice, suggestions, brainstorming,
explanations and summaries are answered as a plain `MESSAGE`, and "sales are
slow" is a conversation to have, not a task to prepare. A task, meeting or CRM
update is only prepared when the organizer asks for one (or answers a pending
draft). A reply that reports what the organization or its agents did ("this
month we've automated 12 tasks") is kept; only Laura's own claim to have
created, scheduled or sent something is still withdrawn.

Laura answers first and asks after. A question, analysis, advice or content
request gets a full answer in the same turn, built from the conversation, the
organizer's data and stated assumptions, with at most one or two short
questions at the end to go deeper. She asks before answering only for what
must not be guessed: which customer or record, an email address, a task or
meeting date, or which pending draft is meant. A name with exactly one CRM
match is used at once and named ("I used John Carter at Acme Ltd."); the
confirmation question still travels with any draft. Several matches, or only a
close spelling, are asked about first. A reply that only promises work, or asks
to confirm the single match before doing anything, is sent back to the model
(at most twice) with the instruction to do the work in this turn. An email written straight into
the reply (a `Subject:` line) is handled like any other email draft below.

Requests for content are written in the same turn, never answered with only a
question. When the content is something to send, publish or launch, the turn
is both a conversation and a task:

| Content | Result | Task title (department) |
|---|---|---|
| Email | `TASK_PROPOSAL` | `Send email: <subject>` |
| Message to someone | `TASK_PROPOSAL` | `Send message: <topic>` |
| Social post | `TASK_PROPOSAL` | `Publish post: <topic>` (`MARKETING`) |
| Ad copy | `TASK_PROPOSAL` | `Launch ad: <topic>` (`MARKETING`) |
| Plan, ideas, analysis | `MESSAGE` | none |

- `reply.content` holds a short lead-in, the line "I've also prepared a task
  to send it, ready for your review.", then the complete content.
- The task's `description` is `Draft:` followed by the same content, within
  Main Backend's 10,000-character limit.
- The service, not the model, decides this: the model only labels what it
  wrote. Such a task is always new work. It never continues an unrelated open
  draft, so "it's about how to be a setter" can no longer fill in a pending
  follow-up's due time.
- Dates inside the content ("invite them to Friday's launch") are not asked
  about as the task's deadline.

When the organizer's token is forwarded (§1), the model also has read-only
lookups over the organizer's own dashboards. Nothing new was added to Main
Backend: these are its existing organizer routes, called as the organizer, so
Main Backend applies the organizer's role exactly as it does for the app (the
ROI dashboard, for example, is for owners and admins).

| Lookup | Main Backend route | Answers |
|---|---|---|
| `get_roi_dashboard(range)` | `GET /api/v1/roi-dashboard?range=7_DAYS\|30_DAYS\|90_DAYS` | ROI report: measured automation vs the previous period, estimated hours and money saved, 30-day projection, savings by category, tasks by agent, weekly trend, CRM pipeline |
| `get_business_overview(days)` | `GET /api/v1/organizer-dashboard/summary?days=2..30` | Today's tasks and overdue count, meetings scheduled, hours and money saved, with comparisons |
| `get_task_overview()` | `GET /api/v1/organizer-dashboard/task-overview` | This week's tasks (total, completed, in progress, pending, overdue) vs last week, by department |
| `get_top_priorities(limit)` | `GET /api/v1/organizer-dashboard/top-priorities?limit=1..20` | Highest-priority open tasks |
| `get_ai_workforce(days)` | `GET /api/v1/agent-workforce/dashboard?from&to` | Each agent's runs, success rate, proposals and tasks |
| `get_crm_revenue(group_by)` | `GET /api/v1/crm/analytics/revenue?groupBy=stage\|month` | Pipeline value and deal counts per currency |
| `list_recent_calls_and_meetings(kind, limit)` | `GET /api/v1/call-intelligence?kind=CALL\|MEETING&limit=1..50` | Recorded calls and meetings, newest first: who with, when, what was proposed |
| `get_call_or_meeting_details(source_type, source_id)` | `GET /api/v1/call-intelligence/{sourceId}/details?sourceType=...` | One call or meeting: summary, sentiment, customer health, notable quotes, proposals already made (no audio, no transcript) |
| `list_pending_follow_ups(limit)` | `GET /api/v1/calendar/follow-ups?status=PENDING&limit=1..50` | Calls and meetings where a follow-up was promised and is still open |
| `list_crm_records(object_type, provider, not_updated_for_days, limit)` | `GET /api/v1/crm/records?objectType=...&updatedTo=...&limit=1..100` | Synced CRM records with key fields and the CRM's last update; `not_updated_for_days` finds stale deals |

These last four are what "what happened on my last call", "create tasks from
my last call", "who owes me a response" and "which deals are at risk" run on.
Deal risk is read from the CRM's own update date, the only activity signal
Main Backend holds for a deal, and Laura says so in the answer.

- Each call is a `tool_started` / `tool_finished` activity with the lookup's
  name as `tool` (for example "Pulling your ROI dashboard").
- Responses are compacted for the model: daily series become weekly totals,
  ids and chart-only fields are dropped. Every `UNAVAILABLE` value stays
  `UNAVAILABLE` and the model is told never to report it as zero, to call
  estimates estimates, and never to add CRM revenue to money saved.
- "Give me an ROI report" produces a structured answer from the live data:
  a headline, the key numbers against the previous period, what drove them,
  the projection, and concrete recommendations — as the same HTML `reply.content`.
- A `403` (the organizer's role may not see that dashboard), a `401` (expired
  session) or an outage is explained to the organizer; no number is ever
  guessed. Each call has its own timeout (`CHAT_BUSINESS_TIMEOUT_SECONDS`).
- The queued JSON transport (`AI_CHAT_TURN_JOB`) sends no token, so there the
  dashboards are off and the rest of the turn is unchanged.

## 4D. Several pieces of work in one turn

"Follow up with John tomorrow, update his CRM and schedule a meeting next
week" is prepared whole, in one turn: three drafts, each for approval.

- The response carries every draft in `results` (2 to 6 entries, each the same
  shape as `result`); `result` is always `results[0]`, so an older Main Backend
  that reads only `result` still ingests one. A turn with one draft has no
  `results`.
- Draft ids stay stable per message: the first is `chat-draft-{kind}-{messageId}`,
  the others `chat-draft-{kind}-{messageId}-2`, `-3`, ... A replay returns the same ids.
- The reply ends with an "Also prepared:" list naming each further draft and,
  for one that still needs something, its first question. Those questions are
  answered in later turns through `pendingDrafts`, as for any draft.
- A multi-step request ("get Acme ready for closing") works the same way: Laura
  reads the customer's context, recent calls and meetings, CRM records, calendar
  and business memory first, then returns every resulting draft in `results`
  (follow-up emails with their send tasks, internal tasks, the CRM update) with
  the reply as the executive summary: where things stand, what is missing, what
  was prepared, what to do next. "Prepare me for tomorrow's meeting" is a
  `MESSAGE`: the meeting, its attendees' history and open items as a brief.
- Dates in the message are not assigned to a further draft that lacks one; that
  draft asks for its own date.
- Main Backend ingests each entry of `results` as its own proposal
  (`ai-chat-turn.service.ts`), returning `proposals` beside the first `proposal`.

Task planning rides on the same proposal: when the organizer asks Laura to plan
or break down a task, the `TASK` payload carries suggested `subtasks` (a
checklist), `dependencies`, `requiredAttachments`, a `reminder` and a `dueDate`
with the reason in the reply. The Add Task form can send its title and
description as a chat turn and show these as suggestions.

## 5. Idempotency

Shared by both transports, keyed by `organizationId` + `idempotencyKey`. The
fingerprint covers the structured request (except `context.currentTime`),
`requester`, and each file's SHA-256, name and size.

| Case | Result |
|---|---|
| Identical replay | the stored response (SSE: the stored `result`) |
| Concurrent duplicate | waits for the first; never a second model run |
| Same key, different input | `409` before any stream |
| Failure or disconnect | nothing stored; a retry runs again |
| Crashed attempt | its lease (`CHAT_LEASE_SECONDS`, 45 s) expires; a retry runs again |

Storage, kept 7 days:

- `REDIS_URL` set: Redis, shared by every replica on every host. Main Backend's
  Redis can be reused; every key starts with `noltra-ai:idempotency:`. Each
  check-then-write is one atomic Lua script.
- `REDIS_URL` unset: SQLite on the data volume, shared by every process on that
  host only. Use Redis as soon as replicas run on more than one host.

## 6. Errors before the stream

Bounded JSON `{code, message, retryable}`:

| HTTP | Code | Retryable |
|---|---|---|
| 400 | `INVALID_CHAT_REQUEST` (bad JSON, field, or multipart) | no |
| 401 | `UNAUTHORIZED` | no |
| 409 | `IDEMPOTENCY_CONFLICT` | no |
| 411 | `LENGTH_REQUIRED` (multipart without `Content-Length`) | no |
| 413 | `UPLOAD_TOO_LARGE` | no |
| 415 | `UNSUPPORTED_FILE_TYPE` | no |
| 422 | `INVALID_ATTACHMENT`, `CHAT_RESULT_INVALID`, `CHAT_RESULT_UNAVAILABLE`, `MODEL_REJECTED_REQUEST` (the model refused the message or a file; sending it again cannot work) | no |
| 408 | `CHAT_TIMEOUT` | yes |
| 429 | `RATE_LIMITED` | yes |
| 500 | `INTERNAL_ERROR` | yes |
| 503 | `MODEL_UNAVAILABLE`, `IDEMPOTENCY_UNAVAILABLE` (Redis unreachable) | yes |

After the stream started, the same codes arrive as one `error` event.

## 7. Configuration

AI Backend:

| Setting | Default | |
|---|---|---|
| `BACKEND_API_URL` | — | Main Backend **host only**, e.g. `https://api.noltra.ai` (no `/api`) |
| `AI_ACTIONS_SHARED_SECRET` | — | Shared with Main Backend |
| `JWT_ACCESS_SECRET` | — | Main Backend's `JWT_ACCESS_SECRET`; verifies the forwarded organizer token (§1). Unset: dashboard lookups are off |
| `CHAT_BUSINESS_TIMEOUT_SECONDS` | `8` | Timeout of each dashboard lookup (§4C) |
| `CHAT_EMIT_CUSTOMER_ID` | `true` | See §4 |
| `CHAT_LLM_TIMEOUT_SECONDS` | `25` | Model budget per turn |
| `REDIS_URL` | — | Shared idempotency store (§5). Required when replicas run on more than one host |
| `CHAT_REQUIRE_CONTENT_LENGTH` | `true` | `411` for a multipart request without `Content-Length` |
| `CHAT_MAX_IMAGE_PIXELS` | `50000000` | Largest image decoded before a turn |
| `CHAT_REPLY_FORMAT` | `html` | `reply.content` as an HTML fragment, or `text` for plain text |

Main Backend:

| Setting | Value |
|---|---|
| `AI_CHAT_STREAM_PATH` | `/api/v1/ai/chat` (its default — remove any override pointing at `/api/v1/chat`) |
| `AI_CHAT_TIMEOUT_MS` | ≥ `32000` (JSON transport) |
| `AI_CHAT_STREAM_TIMEOUT_MS` | `300000` |
