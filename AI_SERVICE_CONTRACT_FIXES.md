# AI service — contract fixes and open items for Main Backend

Response to the two issues raised about `actionId` reconstruction and the
`/api/v1/chat` approval bypass, plus the changes made to satisfy the AI action
clarification contract.

Both reported issues were valid. One was a documentation bug (the AI service code
was already correct); the other was a real defect in the AI service and has been
fixed. Details and the resulting Main Backend action items are below.

---

## Summary

| # | Issue | Where the defect was | Status |
| --- | --- | --- | --- |
| 1 | `actionId` reconstruction contradiction | AI docs only — code was correct | Fixed (doc) |
| 2 | `/api/v1/chat` could bypass OWNER/ADMIN approval | AI service code | Fixed (code) |
| 3 | `invitees` contained display names | AI service code | Fixed (code) |
| 4 | Non-meeting outcomes returned no action | AI service code | Fixed (code) |
| 5 | `inputType` casing | Contract wire format | Changed — **please confirm** |

Main Backend action items are listed in the last section. Only items 5, 6 and 7
need work on your side; the rest are informational.

---

## 1. `actionId` — contradiction resolved, one rule only

You were right, and the rule you stated is the one the AI service implements.

The contradiction was in `AI_SERVICE_ROUTES_API.md` only. The service code never
reconstructed a sequence — the stale paragraph describing `requestId` + `actionType`
+ sequence 1 was left over from an earlier draft and has been **deleted**. The
correct paragraph above it stands as the single rule.

The implemented rule, unchanged, is exactly:

1. If `proposal.actionId` is present → use it verbatim.
2. Else, parse it out of `proposal.proposalId`, which is `{requestId}:{actionId}`.
3. Otherwise → reject with **HTTP 422**. Never guess a sequence.

Implementation: `_resolve_proposal_action_id` in `app/routers/ai_jobs.py`.

```python
if proposal.action_id:
    return proposal.action_id
prefix = f"{proposal.request_id}:"
if proposal.proposal_id and proposal.proposal_id.startswith(prefix) and len(proposal.proposal_id) > len(prefix):
    return proposal.proposal_id[len(prefix):]
raise HTTPException(status_code=422, detail="Could not determine the original actionId: ...")
```

So the `meeting-001` / `meeting-002` mis-targeting you described cannot occur, and
`AI cannot change a proposal action identifier during refinement` will not be
triggered by this path. `/actions/refine` always echoes back the `actionId`,
`actionType` and `proposedByAgent` it received.

**One requirement on your side:** send either `actionId` or a `proposalId` formatted
as `{requestId}:{actionId}` on every refine call. If neither is present the request
is refused with 422 rather than resolved against a guessed id — this is deliberate,
because a silent wrong-action update is worse than a failed request.

---

## 2. `/api/v1/chat` approval bypass — fixed

Your analysis was correct, and the problem was slightly worse than described.

`POST /api/v1/chat` built its request context without the read-only flag, so the
orchestrator could invoke mutating tools (`tasks.create_task`, `crm.*`,
`calendar.create_event`, `email.send_message`) directly using the caller's own Bearer
token, with no proposal and no OWNER/ADMIN approval. `POST /api/v1/agents/{agent_name}/run`
had the identical hole — closing only `/chat` would have achieved nothing, since the
same tools were reachable through that route.

A second, deeper problem: the existing read-only mechanism only filtered which tool
*specifications* were shown to the model. It did not prevent execution. A model that
called a withheld tool anyway would still have had it executed. That made the
guarantee advisory rather than enforced.

Three changes:

**a. Both user-facing routes are now read-only.**

```python
# app/routers/chat.py and app/routers/agents.py
ctx = RequestContext(
    ...,
    read_only_only=True,
)
```

**b. Read-only is now enforced at the execution boundary**, not only by hiding specs
(`src/agents.py`, `AgentRunner.run`):

```python
if read_only and not self.registry.get(name).read_only:
    return f"Error: {name} is not available on a read-only request.", {...}
```

The tool is not executed, nothing is written, and the model is told why.

**c. Test coverage** asserts the refusal rather than the old behavior
(`tests/test_api.py::test_chat_refuses_a_mutating_tool_even_when_the_model_calls_one`),
verifying that no tool call reaches the registry at all.

The resulting guarantee now matches the rule you asked for: **no route on the AI
service creates a Task or Meeting.** Call, meeting and chat sources all return action
proposals only; the real Task or Meeting is created solely by Main Backend after
OWNER/ADMIN approval. `/api/v1/ai/chief-of-staff/reply` already had this flag set and
was never affected.

> **Breaking change.** If any frontend or service currently relies on `/api/v1/chat`
> or `/api/v1/agents/{agent_name}/run` to create tasks, that path now returns an
> explanation instead of performing the action, and must move to the proposal flow.
> We believe nothing does, since Main Backend does not call these routes — please
> confirm for the frontend.

---

## 3. `invitees` — email addresses only

Implemented as specified. The transcript extraction tool accepts "names or emails",
and those values were previously copied straight into `invitees`, which is how
`Hassan` and `saurav sarkar` reached you as invitees.

Now every attendee is validated. Valid email addresses go into `payload.invitees`;
anything that is not an email address is removed and turned into a clarification
question instead:

```json
{
  "id": "meeting-invitee-emails",
  "field": "invitees",
  "question": "What are the email addresses for Hassan, saurav sarkar?",
  "inputType": "text",
  "required": true
}
```

The same filter is applied to `/actions/refine` output, so an answer that supplies a
name rather than an address is re-asked instead of being stored as an invitee.
`payload.invitees` is therefore always a list of email addresses, possibly empty.

---

## 4. One action per requested outcome

Previously only `tasks.create_task` and `calendar.create_event` produced actions.
Every other extracted outcome — email, CRM, support, reminder — was silently dropped,
so "send the quotation" returned no action at all.

These now become `CREATE_TASK` proposals, matching the contract's own example:

```json
{
  "actionId": "source-google_meet-123-task-001",
  "actionType": "CREATE_TASK",
  "proposedByAgent": { "id": "...", "name": "Vizzy", "type": "OPERATIONS" },
  "payload": {
    "title": "Send the quotation to Hassan",
    "description": "Attaching the quotation we discussed.",
    "priority": "MEDIUM"
  },
  "confidence": 0.75,
  "evidence": []
}
```

Expect a higher volume of `CREATE_TASK` actions than before, and expect a single
source to produce several actions (one meeting plus one or more tasks). `actionId`
remains deterministic and stable on retry: `{jobId}-task-{seq}` and
`{jobId}-meeting-{seq}`, zero-padded to three digits.

---

## 5. `inputType` is now lowercase — please confirm

The contract document shows `"inputType": "datetime"` in lowercase, while our
previously agreed `AI_SERVICE_ROUTES_API.md` specified uppercase (`"TIME"`). We have
switched to **lowercase** to match the new contract:

```
text | date | time | datetime | choice | number
```

Inbound values are normalized case-insensitively, so proposals you have already
stored containing `"DATETIME"` continue to validate on `/actions/refine` and do not
need migrating.

**Please confirm your validator accepts lowercase.** If Main Backend validates a
strict uppercase enum, every clarification question will fail validation. This is a
one-line change for us to revert if uppercase is what you actually enforce.

---

## Main Backend action items

1. **Confirm the `inputType` enum casing** (section 5). This is the only change that
   can break the integration outright, so please verify before release.

2. **Always send `actionId` or `proposalId`** on `POST /api/v1/ai/actions/refine`.
   A request with neither now returns 422 rather than a guessed id (section 1).

3. **Confirm nothing depends on `/api/v1/chat` or `/api/v1/agents/{agent_name}/run`
   for writes** (section 2). Main Backend does not call them; this is a question about
   the frontend and any other service.

4. Accept `payload.invitees` as a possibly-empty list of email addresses, and handle
   the new `meeting-invitee-emails` question id (section 3).

5. Accept multiple actions per source, including `CREATE_TASK` actions for email and
   CRM outcomes (section 4).

6. `durationMinutes` is now always present on `SCHEDULE_MEETING`, including while
   `startsAt` is still unanswered, matching the contract example. We default it to
   **30**; the contract example shows **60**. Tell us which you want and we will
   align.

Unchanged and still guaranteed: the AI service never creates Tasks or Meetings, never
guesses a date, time or timezone, uses only `context.effectiveTimezone` to interpret
relative dates, converts to UTC itself using the platform timezone database rather
than asking the model to do the arithmetic, and preserves `actionId`, `actionType`
and `proposedByAgent` across refinement.
