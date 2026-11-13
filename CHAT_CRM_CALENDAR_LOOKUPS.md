# AI Chat: CRM and Calendar Lookups

How `POST /api/v1/ai/chat` uses the internal *Customer and Calendar Context
API* routes, and what Main Backend must send and render for it.

## 1. Request change (required)

Add the organizer of the turn to the chat request:

```json
{
  "schemaVersion": "1.0",
  "organizationId": "6a...",
  "requester": { "userId": "6b...", "name": "Business Owner" },
  "...": "unchanged"
}
```

- `requester.userId` is the only `requesterUserId` the AI Backend sends to the
  context routes. The model never supplies it.
- `requester` is optional. Without it, the AI Backend makes no lookups and the
  turn behaves exactly as it did before.
- `requester` is part of the idempotency fingerprint, so a retry of the same
  turn must send the same value.

## 2. What the AI Backend reads

All reads go to `GET /api/v1/ai-internal/organizations/{organizationId}/...`.
Each one sends `x-ai-actions-secret` and `requesterUserId`.

| When | Route | Bounds |
|---|---|---|
| The organizer asks about a person or company (model lookup) | `customers?search=` | `limit=10` |
| A customer was returned by a search in the same turn | `customers/{id}` | every limit `5`, notes `3` |
| A meeting invitee is named without an email | `customers?search={name}` | `limit=10`, at most 5 names per turn |
| A meeting has a date but no time | `calendar/availability` | that local day; starts no earlier than now |
| A meeting time is chosen in this turn | `calendar/events` | from 12h before the start until its end, `limit=100` |
| The organizer asks about their schedule (model lookup) | `calendar/events`, `calendar/availability` | at most 31 days (events) and 14 days (availability) |

Availability calls send the turn's `effectiveTimezone` (or the timezone the
organizer named), `suggestionDurationMinutes` (the meeting length, clamped to
15–240), `bufferMinutes=15` and `suggestionLimit=5`.

If a lookup fails or times out (5s), the turn falls back to the old behaviour:
it asks for the email or the time. A calendar that reports `UNAVAILABLE` is
never treated as free.

## 3. New clarification questions

These use the existing `CLARIFICATION` result. Questions with
`inputType: "choice"` now carry `options: [{label, value}]`, and the frontend
should render them as buttons. When the organizer picks one, send the option's
`value` (or its `label`) as the organizer's next message.

### CRM match: confirmation is always required, even for a single match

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

- **Several matches:** one option per candidate that has an email, plus
  `None of these` (`NONE`). The question text lists every match, including
  any with no email on file.
- **No match:** the AI asks for the email (`inputType: "email"`, id
  `invitee-email-{name}`).
- A CRM email is only put in `invitees` after the organizer has picked it,
  and only if it appeared in an `invitee-crm-*` question of the pending
  draft. **Main Backend must keep echoing pending drafts' `questions` (`id`
  and `question`)**, because that echo is how the AI knows the organizer was
  offered that address.

### Free slots for a date without a time

```json
{
  "id": "meeting-start-time",
  "field": "startsAt",
  "question": "On November 14, 2026 you're free at 10:00 AM and 3:00 PM (Asia/Dhaka). Which time should the meeting start?",
  "inputType": "choice",
  "options": [
    { "label": "10:00 AM–10:30 AM", "value": "2026-11-14 10:00" },
    { "label": "3:00 PM–3:30 PM", "value": "2026-11-14 15:00" }
  ]
}
```

Only slots from `availability.suggestions` are offered. If there are none,
the AI asks for a time (`inputType: "datetime"`).

### Clash with an existing event

If the time chosen in this turn overlaps an existing event, the AI leaves
`startsAt` empty and asks:

```json
{
  "id": "meeting-start-conflict",
  "field": "startsAt",
  "question": "You already have \"Board review\" from 2:30 PM–3:30 PM on November 14, 2026, which overlaps 3:00 PM. You're free that day at 10:00 AM. Which time should the meeting start? Or reply \"keep 3:00 PM\" to keep it anyway.",
  "inputType": "choice",
  "options": [
    { "label": "10:00 AM–10:30 AM", "value": "2026-11-14 10:00" },
    { "label": "Keep 3:00 PM anyway", "value": "keep 2026-11-14 15:00" }
  ]
}
```

The organizer can keep the clashing time only after this question has been
asked on the pending draft.

## 4. Response fields read

These are confirmed against the live backend (`api.noltra.ai`, 2026-11-13).
The AI reads only these fields and ignores anything it cannot parse:

- **Customers:** `items[].id`, `name`, `email`, `company`, `jobTitle`, and
  `pagination.total`.
- **Availability:** `availability.availability`, `dataAvailability.availability`,
  and `availability.suggestions[]` with `startsAt`/`endsAt`.
- **Events:** `items[]` with `startsAt`/`endsAt`, `title` and `status`. Paging
  fields (`page`, `limit`, `total`, `pages`) are at the top level. Events with
  status `CANCELLED` or `FAILED` are not treated as busy.

## 5. Open question

Availability returned only 1 suggestion on a day with no busy events, even
though `suggestionLimit=5` was sent. Is that expected (business hours, or one
suggestion per day)?
