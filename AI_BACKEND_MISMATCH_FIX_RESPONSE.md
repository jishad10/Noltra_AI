# AI Backend Response — Mismatch Fix Handoff

This is the AI Backend's response to your "AI Backend Mismatch Fix Handoff" doc.
All five items are implemented and every acceptance check at the bottom of your
doc passes (71 tests, including new ones written specifically against your
acceptance checks). This file describes exactly what changed, plus a short list
of things we need confirmed or done on your side.

## Status

| # | Item | Status |
| --- | --- | --- |
| 1 | Enable agent catalog bootstrap | Done — see caveat on env flag below |
| 2 | Preserve exact action ID via `proposalId` | Done |
| 3 | Correct timezone conversion | Done |
| 4 | Use Main Backend agent IDs | Already true; outdated docs/examples fixed |
| 5 | Catalog durability note | Acknowledged, documented |

## 1. Agent catalog bootstrap

Bootstrap already read `data.items`/`data.nextCursor` and paginated correctly —
that part needed no code change. What was missing, and is now added:

- **Cold-start gate.** `analyze-source` now checks a `catalog.ready` flag before
  doing anything else. While `AGENT_CATALOG_AUTO_BOOTSTRAP=true`, that flag stays
  `false` from process start until the *first* bootstrap call actually succeeds;
  until then, `analyze-source` returns **`503`** with a retryable message instead
  of running the analysis and returning `actions: []`. Once bootstrap has
  succeeded once, `ready` stays `true` — a later periodic reconciliation failure
  (once every `AGENT_CATALOG_RECONCILE_INTERVAL_SECONDS`, default 900s) just logs
  a warning and keeps serving off the last known-good catalog, since at that
  point it's a refresh, not a cold start.
- This only engages when `AGENT_CATALOG_AUTO_BOOTSTRAP=true`. It's still `false`
  in our `.env.example` default (so a fresh checkout never makes an outbound call
  before `BACKEND_API_URL`/`AI_ACTIONS_SHARED_SECRET` are actually configured) —
  **please confirm this is set to `true` in the deployed environment**, since
  that's the one piece that's an ops/config change rather than code.

Code: [`app/main.py`](app/main.py) (`lifespan`, `_reconcile_agent_catalog_periodically`),
[`src/agent_catalog.py`](src/agent_catalog.py) (`AgentCatalogStore.ready`),
[`app/routers/ai_jobs.py`](app/routers/ai_jobs.py) (`analyze_source_job`).

## 2. Preserve the exact action ID via `proposalId`

`RefineProposalIn` now accepts `proposal.proposalId` (`{requestId}:{actionId}`) as
documented. Resolution order, implemented exactly as specified:

1. `proposal.actionId`, if sent.
2. Otherwise, parsed out of `proposal.proposalId` by stripping the
   `{requestId}:` prefix.
3. Otherwise, the request is rejected with **`422`** — we no longer guess a
   `-001` sequence. The old "reconstruct as `{requestId}-{task|meeting}-001`"
   fallback is gone entirely; it was exactly the assumption your doc correctly
   flagged as unsafe for a source with more than one action of the same type.

```json
// now works exactly per your example
{
  "requestId": "source-zoom_meeting-...-d2",
  "proposal": {
    "proposalId": "source-zoom_meeting-...-d2:source-zoom_meeting-...-d2-meeting-002",
    "actionType": "SCHEDULE_MEETING"
  }
}
→ action.actionId == "source-zoom_meeting-...-d2-meeting-002"
```

**Action needed on your side:** if any in-flight or previously-created proposal
predates this change and has neither `actionId` nor a `proposalId` you can send,
refine will now `422` on it instead of silently guessing wrong. Send `actionId`
explicitly for those, or backfill `proposalId` on read before calling refine.

Code: [`app/routers/ai_jobs.py`](app/routers/ai_jobs.py) (`_resolve_proposal_action_id`),
[`app/schemas.py`](app/schemas.py) (`RefineProposalIn.proposal_id`).

## 3. Correct timezone conversion

This was a real bug, not just a documentation gap: `/actions/refine` was asking
the model to compute the final UTC timestamp itself, with no server-side check
that the arithmetic was actually right. Your example (`3:00 PM Asia/Dhaka` must
resolve to `09:00Z`, not `15:00Z`) is now enforced deterministically:

- The model is no longer allowed to hand back a computed `startsAt`/`dueDate`
  directly. It instead extracts the *pieces* it actually read — a local date
  (`YYYY-MM-DD`), a local time (`HH:MM[:SS]`), and (only if explicitly stated) an
  IANA timezone name — into a new `date_time_resolution` field on its tool call.
- A new module, [`src/timeutils.py`](src/timeutils.py), does the actual
  conversion with Python's `zoneinfo` (platform tz database), never the model's
  own math. We added `tzdata` as an explicit dependency so this is correct
  regardless of the host OS's own tz database.
- Timezone precedence, exactly as you specified: (1) a timezone explicitly
  stated in *this* clarification answer, (2) the timezone the action was already
  carrying in `payload.timezone` (itself originally resolved from
  `context.effectiveTimezone` when the action was first proposed). We don't
  re-consult `context.organization.timezone` inside refine — refine is
  stateless and never re-fetches organization context, so that fallback only
  ever applies during the initial `analyze-source` call.
- If any piece is missing (no timezone anywhere, or no parseable date/time), no
  `startsAt` is set and the existing "still missing required field" clarification
  logic asks for it — same behavior as before, just now impossible to reach with
  wrong math instead of a wrong answer.

We also tightened `analyze-source`'s own system prompt with the same precedence
order and an explicit worked example of the arithmetic, since that path (initial
extraction from a transcript) still asks the model to output an absolute
timestamp directly — see "Known scope note" below.

## 4. Main Backend agent IDs

This was already correct in the running code (every `proposedByAgent` on a new
action comes from the synchronized catalog's real ObjectId) — nothing to fix
there. What we found and fixed: leftover **documentation examples** that still
showed a semantic id like `"operations-agent"` instead of a real ObjectId, in
`AI_SERVICE_ROUTES_API.md`'s and `API_REFERENCE.md`'s `analyze-source`/`refine`
examples. Updated to `"66cc9bdfa847ea856c7b41a1"`-style ids throughout.

## 5. Catalog durability

Acknowledged as-is — no code change requested or made. Documented directly in
[`src/agent_catalog.py`](src/agent_catalog.py)'s module docstring: the current
single-JSON-file store is correct only for a single AI Backend instance on a
persistent filesystem. If this service is ever run as multiple replicas, or on
an ephemeral filesystem (e.g. a container that doesn't persist disk across
deploys), the store needs to move to a shared durable backend (Postgres/Mongo
table, Redis) behind the same three methods (`reconcile`, `apply_event`,
`get_active_agent`) so every instance agrees on one catalog version. Flag this
to us before you scale this service horizontally.

## Known scope note (please read)

The deterministic timezone fix above is fully applied to `/actions/refine`. It
is **not** applied the same way to the *initial* `analyze-source` extraction —
that path still asks the model for an already-computed absolute ISO-8601
timestamp for `calendar.create_event.start_time`/`end_time`, same as before,
because that field is generated against the shared `calendar.create_event` tool
schema used across this whole service (not something specific to
`analyze-source`), and changing its shape would ripple into the general agent
chat flow. We mitigated this the achievable way for now (explicit precedence
order + a worked arithmetic example in the prompt, still with the existing
strict-ISO-8601 validation + clarification-question fallback if the model
doesn't produce one) rather than leaving it silently unaddressed. If you hit a
wrong-arithmetic case coming out of `analyze-source` specifically (as opposed to
`refine`), tell us and we'll scope the same local-date/time/timezone split for
that tool's schema.

## What we need from you

1. Confirm `AGENT_CATALOG_AUTO_BOOTSTRAP=true` (plus `BACKEND_API_URL` and the
   shared secret) is actually set in the deployed AI Backend environment — that
   flag is the one thing in this round that's config, not code, on our side.
2. Start sending `proposal.proposalId` (or `proposal.actionId`) on every
   `actions/refine` call, for every existing and new proposal — refine now
   rejects a request with neither instead of guessing.
3. Double-check any IANA timezone name you send (`context.effectiveTimezone`,
   or one embedded in a clarification answer) is a real `zoneinfo` key — an
   invalid one now fails the conversion (→ clarification question) rather than
   being silently accepted.
4. The two open asks from the previous handoff still stand: keep populating
   `context.effectiveTimezone`/`context.requester` on `analyze-source`, and let
   us know once you're ready for us to treat the internal catalog endpoint as
   stable long-term (versioning, deprecation notice expectations, etc.).

## Tests

71 passed (`uv run pytest`), including new coverage added specifically against
your acceptance checklist: the `503` cold-start gate, `proposalId`-based action
ID recovery (and rejection when neither id is derivable), and the
`3:00 PM Asia/Dhaka → 09:00Z` conversion.
