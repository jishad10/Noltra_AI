# AI Chat: CRM and Calendar Lookups — Main Backend Changes

What changed in `POST /api/v1/ai/chat`, and what Main Backend needs to do.

> The full contract of the one chat API (streaming, file uploads, CRM record
> updates, `customerId`, errors) is in [AI_CHAT_API.md](AI_CHAT_API.md). This
> document covers the customer and calendar questions in detail.

## TL;DR

- **Same endpoint, same request body, same response shape.** Nothing that
  works today breaks.
- **One new optional request field:** `requester`. Send it to turn on CRM and
  calendar lookups.
- **The response gains new values in fields that already exist** (new question
  ids, a new `field` value `"customer"`, more `choice` questions). There are no
  new keys and no new result types.

### Checklist

| # | Owner | Change | Required? |
|---|---|---|---|
| 1 | Main Backend | Send `requester.userId` in every chat request | Yes, to enable lookups |
| 2 | Main Backend | Accept clarification questions with `field: "customer"` | Yes, if you validate `field` |
| 3 | Frontend | Show `options` as buttons for **every** `inputType: "choice"` question | Yes |
| 4 | Main Backend | Keep sending back pending drafts' `questions` (`id` + `question`) and earlier AI replies in `recentMessages` | Yes (already the case) |
| 5 | Main Backend | Allow at least **32s** for the chat HTTP call | Recommended |
| 6 | AI Backend deploy | `BACKEND_API_URL` must be the host only, e.g. `https://api.noltra.ai` (no `/api` suffix) | Yes |

---

## 1. Request: add `requester` (optional)

```json
{
  "schemaVersion": "1.0",
  "turnId": "...",
  "idempotencyKey": "...",
  "organizationId": "6a7d637faaab59e0624cde06",
  "requester": {
    "userId": "6a7d637faaab59e0624cde08",
    "name": "Mahabur rahman"
  },
  "conversation": { "...": "unchanged" },
  "message": { "...": "unchanged" },
  "recentMessages": [ "...unchanged" ],
  "historyPage": { "...": "unchanged" },
  "pendingDrafts": [ "...unchanged" ],
  "context": { "...": "unchanged" }
}
```

| Field | Type | Rules |
|---|---|---|
| `requester` | object, **required** | The **logged-in Noltra user who is chatting with the AI** (the owner or team member sending this message). **Not a CRM customer.** |
| `requester.userId` | string, 1–200 chars, required inside `requester` | That user's id: the same user Main Backend already authenticated for this chat message (the JWT `sub`). It must be an **active** user of `organizationId`. It is used as `requesterUserId` on the internal context routes, which return this user's calendar and the organization's CRM. The model never supplies it. |
| `requester.name` | string, required (may be empty), ≤200 chars | That user's display name. Used so the AI never treats the person chatting as a customer. |

> Customer ids (for example Kongkon's CRM record) are **never** sent by Main
> Backend. The AI finds them itself by searching the CRM.

- **Without `requester` (or without `requester.userId`):** the request is
  rejected with `400 INVALID_CHAT_REQUEST` before any model or lookup work.
- If Main Backend's internal routes are not configured on the AI Backend, no
  CRM or calendar calls are made, and the AI says it can't check the CRM
  instead of guessing.
- `requester` is part of the idempotency fingerprint, so a retry with the same
  `idempotencyKey` must send the same `requester`.

## 2. Response: same shape, new values

There are no new keys. The result types are still `MESSAGE`, `CLARIFICATION`,
`TASK_PROPOSAL` and `MEETING_PROPOSAL`.

| Existing field | New values it can carry |
|---|---|
| `result.questions[].field` | `"customer"` (in addition to `title`, `startsAt`, `invitees`, `platform`, `dueDate`) |
| `result.questions[].id` | `customer-crm-{name}`, `invitee-crm-{name}`, `meeting-start-conflict--on-{date}`, `meeting-start-time--on-{date}` |
| `result.questions[].inputType` | `"choice"` now appears for customer confirmation, free slots and clashes (before: platform only) |
| `result.questions[].options` | `[{ "label", "value" }]` on every `choice` question |
| `reply.content` | May end with extra lines (see §4) |
| Task `description` / meeting `agenda` | May include `Customer: {name} ({company}, {email})` after the organizer confirms a customer |

## 3. New clarification questions

All of these come inside the existing `CLARIFICATION` result. When the
organizer taps an option, send the option's `value` (or its `label`) as the
organizer's next chat message, the same way typed answers are sent today.

### 3.1 Customer mentioned in any request: `field: "customer"`

Whenever the organizer mentions a person or company in **any** request (task,
meeting or question), the AI searches the CRM. It **always asks the organizer
to confirm, even when there is only one match.**

**One match:**

```json
{
  "id": "customer-crm-kongkon",
  "field": "customer",
  "question": "I found kongkon (kongkon@gmail.com) in your CRM. Is this the Kongkon you mean?",
  "inputType": "choice",
  "required": true,
  "options": [
    { "label": "Yes, kongkon", "value": "kongkon@gmail.com" },
    { "label": "No, someone else", "value": "NONE" }
  ]
}
```

**Several matches:** the question text lists every match. There is one option
per match (value: the customer's email, or `name (details)` if they have no
email), plus `{ "label": "None of these", "value": "NONE" }`.

**No match:** no question is asked. A note is added to the reply instead
(§4), and the task or meeting is still prepared.

**After the organizer confirms:**
- **Task:** `description` gets `Customer: kongkon (kongkon@gmail.com)`.
- **Meeting:** `agenda` gets the same line. If that person is also an
  invitee, their email goes into `invitees` without asking again.
- The same customer is not asked about again later in the conversation.

For a `MESSAGE` result (a plain question such as "How is John doing?"):
with exactly one CRM match Laura answers from it and ends with
`I used John Carter (Acme Ltd., john@acme.test) from your CRM for John; tell me
if you meant someone else.`; with several matches, or only a close spelling,
she asks which one in `reply.content` before answering, because `MESSAGE`
carries no questions. Drafts (task, meeting, CRM update) always carry the
confirmation question, also for a single match.

### 3.2 Meeting invitee without an email: `field: "invitees"`

Same rule: a CRM match is confirmed before its email is used.

```json
{
  "id": "invitee-crm-john",
  "field": "invitees",
  "question": "I found John Smith (Acme Ltd., john@acme.com) in your CRM. Is this the John you want to invite?",
  "inputType": "choice",
  "required": true,
  "options": [
    { "label": "Yes, invite John Smith", "value": "john@acme.com" },
    { "label": "No, someone else", "value": "NONE" }
  ]
}
```

If the CRM has no match, the AI asks for the email as before
(`inputType: "email"`, id `invitee-email-{name}`), with the text "I couldn't
find John in your CRM. What email address should be used to invite them?"

### 3.3 Meeting date without a time: free slots

```json
{
  "id": "meeting-start-time--on-2026-11-14",
  "field": "startsAt",
  "question": "On November 14, 2026 you're free at 10:00 AM and 3:00 PM (Asia/Dhaka). Which time should the meeting start?",
  "inputType": "choice",
  "required": true,
  "options": [
    { "label": "10:00 AM–10:30 AM", "value": "2026-11-14 10:00" },
    { "label": "3:00 PM–3:30 PM", "value": "2026-11-14 15:00" }
  ]
}
```

The AI offers only slots returned in `availability.suggestions`. If there are
none, or the calendar is `UNAVAILABLE`, it asks for a time as before
(`inputType: "datetime"`).

### 3.4 Meeting time clashes with an existing event

`startsAt` is left out of the draft until the organizer decides:

```json
{
  "id": "meeting-start-conflict",
  "field": "startsAt",
  "question": "You already have \"Board review\" from 2:30 PM–3:30 PM on November 14, 2026, which overlaps 3:00 PM. You're free that day at 10:00 AM. Which time should the meeting start? Or reply \"keep 3:00 PM\" to keep it anyway.",
  "inputType": "choice",
  "required": true,
  "options": [
    { "label": "10:00 AM–10:30 AM", "value": "2026-11-14 10:00" },
    { "label": "Keep 3:00 PM anyway", "value": "keep 2026-11-14 15:00" }
  ]
}
```

## 4. Extra lines in `reply.content`

These lines are appended after the main reply, separated by a blank line. The
reply never claims that anything was created or sent.

| When | Line |
|---|---|
| A mentioned customer is not in the CRM (task/meeting) | `I couldn't find John in your CRM, so this isn't linked to a customer record.` |
| A mentioned customer is not in the CRM (plain question) | `I couldn't find John in your CRM.` |
| One message asked for several things | `Next, I'll prepare: Follow up with Kongkon tomorrow.` |

Example: the client's scenario, run live against the Noltra CRM.

> **Organizer:** Laura, I spoke with Kongkon. He wants a proposal by Friday. Follow up with him tomorrow.
>
> **Laura:** To prepare the task proposal, I need a few details:
> - I found kongkon (kongkon@gmail.com) in your CRM. Is this the Kongkon you mean?
> - What time on November 20, 2026 is the task due?
>
> Next, I'll prepare: Follow up with Kongkon tomorrow.

## 5. What Main Backend must keep sending back

The AI verifies a confirmation against what it actually showed the organizer.
A customer email is only used when that exact record appeared earlier in one of
these:

- a pending draft's `questions[].question` (and `questions[].id`), or
- an earlier AI message's `content` in `recentMessages`.

Store and echo both **unchanged**. If they are missing or edited, the AI asks
for confirmation again; it does not guess.

## 6. Internal routes the AI Backend calls

All are `GET /api/v1/ai-internal/organizations/{organizationId}/...` with
`x-ai-actions-secret` and `requesterUserId = requester.userId`. Each call has
a 5s timeout. A failed call falls back to the old behaviour (ask instead of
look up).

| When | Route | Parameters |
|---|---|---|
| A person or company is mentioned, or a meeting invitee has no email | `customers` | `search={name}`, `limit=10`; at most 8 searches per turn |
| The organizer asks about a confirmed customer | `customers/{customerId}` | all limits `5`, `noteLimit=3`; only ids returned by a search in the same turn |
| A meeting date without a time | `calendar/availability` | that local day (from now if today), `timezone`, `suggestionDurationMinutes` (15–240), `bufferMinutes=15`, `suggestionLimit=5`, `conflictLimit=20` |
| A meeting time is chosen | `calendar/events` | 12h before the start until its end, `limit=100` |
| The organizer asks about their schedule | `calendar/events` / `calendar/availability` | ≤31 days / ≤14 days |

**Fields read** (checked against `api.noltra.ai` on 2026-11-13):

- **Customers:** `items[].id`, `name`, `email`, `company`, `jobTitle`, and
  `pagination.total`.
- **Availability:** `availability.availability`,
  `dataAvailability.availability`, and `availability.suggestions[].startsAt` /
  `endsAt`.
- **Events:** `items[].startsAt`, `endsAt`, `title` and `status`, with paging
  (`page`, `limit`, `total`, `pages`) at the top level. Events with status
  `CANCELLED` or `FAILED` are not treated as busy.

## 7. Timing

The model budget is 25s. Lookups after the model add up to about 6s. Main
Backend's HTTP timeout for `/ai/chat` should therefore be **at least 32s**.

## 8. Open questions for Main Backend

1. Availability returned only **1** suggestion on a day with no busy events,
   even though `suggestionLimit=5` was sent. Is that expected (business hours,
   or one suggestion per day)?
2. Creating a calendar event failed with `503 "Microsoft Graph is unavailable"`
   while Outlook showed as connected and default. Two `FAILED` test records
   titled "[AI test] Clash check - safe to delete" (Nov 14) were left behind
   and can be deleted.
3. ~~Tasks have no customer field.~~ Resolved: Main Backend accepts
   `customerId` on task and meeting drafts, and the AI now sends the confirmed
   customer's id there (see [AI_CHAT_API.md](AI_CHAT_API.md) §4). The customer
   is still also named in `description`/`agenda` for the organizer.
