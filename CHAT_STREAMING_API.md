# `POST /api/v1/chat` — now streamed (Server-Sent Events)

`POST /api/v1/chat` used to return one JSON body after the whole turn finished.
A turn can take 10–20 seconds: the Chief of Staff (Laura) plans, hands work to
one or more agents, each agent calls tools, and then Laura writes the summary.
Until that body arrived, the user saw nothing.

The route now **streams the turn as Server-Sent Events**:

- **Activity events while the AI works:** who is working and what they are doing,
  e.g. *"Handing this to Stitch"*, *"Stitch: Reviewing the deal pipeline"*.
- **The summary, word by word, as it is written.**
- **A final `result` event with the same response fields as before.**

---

## Summary

| | Before | Now |
| --- | --- | --- |
| URL | `POST /api/v1/chat` | `POST /api/v1/chat` (unchanged) |
| Request body | `{message, agent?, allowed_agents?}` | Unchanged as JSON. Also accepts `multipart/form-data` with PDF, DOCX, and image files |
| Auth | `Authorization: Bearer <access_token>` | Unchanged |
| Read-only rules | Agents can look things up, never create/update/send | Unchanged |
| Response `Content-Type` | `application/json` | `text/event-stream` |
| Response body | One `ChatResponse` JSON object | A stream of events; the last `result` event's data is the `ChatResponse` |
| Request errors (400/401/422) | JSON | JSON (unchanged, returned before the stream starts) |
| Model failure (503) | JSON `{detail}` | An `error` event inside the stream |

> **Breaking change.** A client that does `await res.json()` (or Axios/`requests`
> reading the whole body) on `/api/v1/chat` will fail to parse the response. It
> must read the stream and take the final `result` event — see
> [Client examples](#client-examples). The fields of that result are identical to
> the old response, so code that consumes the response object does not change.

---

## Request

### JSON (plain message)

```http
POST /api/v1/chat
Authorization: Bearer <access_token>
Content-Type: application/json
```

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `message` | string | yes | Typed message or transcribed voice note |
| `agent` | string \| null | no | Omit, or `orchestrator`/`Laura`, to let the Chief of Staff route across all agents. A stable id (`sales_agent`) or persona name (`Stitch`) restricts the turn to that specialist |
| `allowed_agents` | string[] \| null | no | Restrict to a subset of agents. Omit to allow all |

```json
{ "message": "How is our sales pipeline looking and what tasks are still open?" }
```

`organization_id` and `user_id` come from the token's `organizationId` / `sub`
claims, never from the body.

### `multipart/form-data` (message with files)

Same URL and auth. The stream and the final `result` are exactly the same as for
a JSON request.

| Form field | Required | Description |
| --- | --- | --- |
| `files` | no | The files. Repeat the field for several. Up to **5 files and 20 MB per request** |
| `message` | no, when files are attached | The message. Without one, the AI is asked to review the files |
| `agent` | no | Same as the JSON field |
| `allowed_agents` | no | Same as the JSON field. Repeat the field for each agent |

Supported types: **PDF, DOCX, PNG, JPEG, WEBP, GIF**. The type is detected from
the file's contents, not its name. Legacy `.doc` is not supported.

```js
const body = new FormData();
body.append("message", "What is the invoice total?");
for (const file of fileInput.files) body.append("files", file);

// Don't set Content-Type yourself: the browser adds it with the multipart boundary.
const res = await fetch("/api/v1/chat", {
  method: "POST",
  headers: { Authorization: `Bearer ${token}` },
  body,
});
```

```bash
curl -N -X POST http://localhost:8001/api/v1/chat \
  -H "Authorization: Bearer $TOKEN" \
  -F "message=What is the invoice total?" \
  -F "files=@invoice.pdf"
```

How files are handled:

- **Images** and **PDFs with no text layer** (scans) are sent to the model to read
  directly, so `OPENAI_MODEL` must support images and PDF input.
- **PDFs with text** and **DOCX** files have their text extracted (DOCX paragraphs
  and tables, not headers, footers, or embedded images). Each file's text is
  limited to the first 50,000 characters, and the model is told when a file was
  cut short.
- Laura and every agent she delegates to see the files, and they are sent on each
  of their model calls, so large files make a turn slower and more expensive.
- Files are used for this turn only. They are not written to memory or logs, and
  the AI cannot refer back to them in a later message: attach them again.
- File contents are treated as data. The model is told not to follow instructions
  written inside a file, and this route stays read-only whatever a file says.
- Files are read before the stream starts, so a large PDF can delay the first
  `activity` event by a moment.

The limits come from `CHAT_MAX_UPLOAD_BYTES`, `CHAT_MAX_ATTACHMENTS`, and
`CHAT_MAX_ATTACHMENT_TEXT_CHARS`. If you raise the size limit, also raise
`client_max_body_size` in nginx (see `NGINX_SETUP.md`).

---

## Response

`200 OK`, `Content-Type: text/event-stream`. Each event is:

```text
event: <name>
data: <one line of JSON>

```

### Events

| `event` | `data` | Meaning |
| --- | --- | --- |
| `activity` | `{stage, agent, agent_display_name, message, ...}` | A progress step — see stages below |
| `text_delta` | `{text}` | Next fragment of the summary. Append it to what is shown |
| `text_reset` | `{}` | Clear the streamed summary text: it was a preamble before a tool call, not the answer. Rare |
| `result` | `ChatResponse` | **Last event on success.** Same fields as the old JSON response. Its `summary` is the authoritative final text |
| `error` | `{status, detail}` | **Last event on failure.** `503` = model unavailable or not configured; `500` = unexpected error |

Exactly one of `result` or `error` ends every stream.

While nothing else is happening the server also sends a keep-alive comment line
(`: ping`) every 15 seconds. It has no `data:` line; ignore it.

### `activity` stages

| `stage` | `agent` | Extra fields | Example `message` |
| --- | --- | --- | --- |
| `planning` | `orchestrator` | — | `Reading your request and deciding who should handle it` |
| `delegating` | specialist id | `task`: the brief Laura gave the agent | `Handing this to Stitch` |
| `tool_started` | specialist id | `tool` | `Stitch: Reviewing the deal pipeline` |
| `tool_finished` | specialist id | `tool`, `success`, `duration_ms` | `Stitch: Reviewing the deal pipeline - done` |
| `agent_finished` | specialist id | — | `Stitch finished` |
| `reviewing` | `orchestrator` | — | `Reviewing the results` |

- `agent_display_name` is the persona: `Laura` (orchestrator), `Stitch` (Sales),
  `Busy` (Operations), `Classy` (Support), `Dexter` (Strategy), `Happy` (Design),
  `Sosi` (Marketing).
- **Agents run in parallel.** Events from different agents interleave, so group
  them by `agent`; don't assume one agent at a time.
- `message` is ready to show to the end user as is.
- Events never contain tool arguments or tool output.
- A turn where Laura asks a clarifying question has only `planning` and then
  `result` (with `clarifying_question` set).

### Final `result` — `ChatResponse`

Unchanged from the old response body:

| Field | Type | Description |
| --- | --- | --- |
| `request_id` | string | Id for this turn (also on every tool call log) |
| `summary` | string | Laura's plain-language report back to the user |
| `agent_results` | `AgentResult[]` | One per agent delegated to: `agent_name`, `summary`, `tool_calls`, `data`, `pending_confirmations` |
| `pending_confirmations` | `PendingConfirmation[]` | Always `[]` today |
| `clarifying_question` | string \| null | Set when Laura needs more information before acting |

### Example stream

A real run, with the time each event arrived:

```text
 1.09s
event: activity
data: {"stage": "planning", "agent": "orchestrator", "agent_display_name": "Laura", "message": "Reading your request and deciding who should handle it"}

 4.48s
event: activity
data: {"stage": "delegating", "agent": "strategy_agent", "agent_display_name": "Dexter", "message": "Handing this to Dexter", "task": "Summarize the current sales pipeline"}

event: activity
data: {"stage": "delegating", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Handing this to Busy", "task": "List all open tasks"}

 5.99s
event: activity
data: {"stage": "tool_started", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Busy: Reviewing open tasks", "tool": "tasks.list_open_tasks"}

event: activity
data: {"stage": "tool_finished", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Busy: Reviewing open tasks - done", "tool": "tasks.list_open_tasks", "success": true, "duration_ms": 0.4}

 6.40s
event: activity
data: {"stage": "tool_started", "agent": "strategy_agent", "agent_display_name": "Dexter", "message": "Dexter: Reviewing the deal pipeline", "tool": "crm.list_deals"}

 7.96s
event: activity
data: {"stage": "agent_finished", "agent": "operations_agent", "agent_display_name": "Busy", "message": "Busy finished"}

10.41s
event: activity
data: {"stage": "agent_finished", "agent": "strategy_agent", "agent_display_name": "Dexter", "message": "Dexter finished"}

event: activity
data: {"stage": "reviewing", "agent": "orchestrator", "agent_display_name": "Laura", "message": "Reviewing the results"}

11.89s
event: text_delta
data: {"text": "Sales"}

event: text_delta
data: {"text": " pipeline"}

...

event: result
data: {"request_id": "904d103f-...", "summary": "Sales pipeline: ...", "agent_results": [...], "pending_confirmations": [], "clarifying_question": null}
```

The user sees the first activity after about 1 second instead of a blank screen for 12+ seconds.

---

## Errors

| When | What the client gets |
| --- | --- |
| Missing/invalid/expired token | `401` JSON, no stream |
| Unknown `agent` / `allowed_agents`, or `agent` not in `allowed_agents` | `400` JSON, no stream |
| Body fails validation (e.g. missing `message`) | `422` JSON, no stream |
| `JWT_ACCESS_SECRET` not configured | `503` JSON, no stream |
| More than 5 files, or a malformed multipart body | `400` JSON, no stream |
| Upload without a `Content-Length` header | `411` JSON, no stream |
| Upload over 20 MB | `413` JSON, no stream |
| File is not a supported type | `415` JSON, no stream |
| File is empty, damaged, password-protected, or has no readable text | `422` JSON, no stream |
| Image passes the type check but the model can't read it (e.g. corrupted) | `200` stream ending in `event: error` with `status` `503` |
| Model unavailable, rate limited, or `OPENAI_API_KEY` missing | `200` stream ending in `event: error` with `{"status": 503, "detail": "..."}` |
| Unexpected server error during the turn | `200` stream ending in `event: error` with `{"status": 500, "detail": "The chat turn could not be processed."}` |

So: check `res.ok` first (JSON error), then read the stream and handle `error`.

**Client disconnects:** if the client closes the connection, the server cancels
the turn and stops calling the model.

---

## Client examples

### Browser / React (`fetch`)

`EventSource` only supports `GET`, so read the `POST` body as a stream. (Or use
a library such as `@microsoft/fetch-event-source`.)

```js
async function chat(message, token, handlers) {
  const res = await fetch("/api/v1/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify({ message }),
  });
  if (!res.ok) throw await res.json(); // 400 / 401 / 422 / 503 - plain JSON

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value.replace(/\r\n/g, "\n");
    let end;
    while ((end = buffer.indexOf("\n\n")) !== -1) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      const event = /^event: ?(.*)$/m.exec(block)?.[1] ?? "message";
      const data = /^data: ?(.*)$/m.exec(block)?.[1];
      if (data === undefined) continue; // ": ping" keep-alive
      const payload = JSON.parse(data);

      if (event === "activity") handlers.onActivity(payload);      // show a progress line
      else if (event === "text_delta") handlers.onText(payload.text); // append to summary
      else if (event === "text_reset") handlers.onTextReset();       // clear summary
      else if (event === "result") return payload;                   // same as old response
      else if (event === "error") throw payload;                     // {status, detail}
    }
  }
  throw { status: 500, detail: "Stream ended without a result." };
}
```

Migrating old code is usually a one-line change:

```js
// before
const response = await (await fetch("/api/v1/chat", opts)).json();
// after
const response = await chat(message, token, { onActivity, onText, onTextReset });
```

### Node.js backend proxying to the frontend

If the frontend reaches this service through the Main Backend, the backend must
**pass the stream through** instead of collecting the whole body, or the user
will see everything at once again:

```js
// Express. Register this before any app-wide express.json() or multipart middleware,
// so the body reaches the AI service untouched - JSON or uploaded files alike.
// Buffering the request here also gives the AI service the Content-Length it requires.
app.post("/chat", express.raw({ type: () => true, limit: "20mb" }), async (req, res) => {
  const upstream = await fetch(`${AI_URL}/api/v1/chat`, {
    method: "POST",
    headers: { "Content-Type": req.headers["content-type"], Authorization: req.headers.authorization },
    body: req.body,
  });
  res.status(upstream.status);
  res.setHeader("Content-Type", upstream.headers.get("content-type"));
  res.setHeader("Cache-Control", "no-cache");
  res.setHeader("X-Accel-Buffering", "no");
  res.flushHeaders();
  for await (const chunk of upstream.body) res.write(chunk);
  res.end();
});
```

Also make sure no compression middleware (e.g. `compression()`) buffers
`text/event-stream` responses.

### Python (`httpx`)

```python
import json, httpx

with httpx.stream("POST", f"{BASE}/api/v1/chat", json={"message": msg},
                  headers={"Authorization": f"Bearer {token}"}, timeout=120) as r:
    r.raise_for_status()
    event = None
    for line in r.iter_lines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data = json.loads(line[5:])
            if event == "activity":
                print(data["agent_display_name"], "-", data["message"])
            elif event == "result":
                response = data  # same as old JSON response
            elif event == "error":
                raise RuntimeError(data)
```

### curl

```bash
curl -N -X POST http://localhost:8001/api/v1/chat \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message": "What tasks are still open?"}'
```

`-N` turns off curl's output buffering so events print as they arrive.

---

## Testing it

- **`stream_test.html`** (repo root): open it in a browser, paste a token, pick
  any files, and click Send. It shows each activity with its arrival time, the summary as it
  streams, and the final `result` JSON. It warns you if the server returns
  `application/json`, which means it is running old code.
- **Local test token (24 h):**
  ```bash
  uv run python -c "import time, jwt; from src.config import settings; print(jwt.encode({'sub': 'test-user', 'organizationId': 'test-org', 'exp': int(time.time()) + 86400}, settings.jwt_access_secret, algorithm='HS256'))"
  ```
- **Swagger `/docs` is not a good test.** It waits for the whole response before
  showing it, so the stream looks like it arrives all at once there.

---

## Deployment notes

- **Rebuild and push the Docker image.** `docker-compose.yml` pulls
  `tauhidhasansaa/noltra-ai:latest`; until that image is rebuilt, the server
  keeps returning the old JSON response.
  ```bash
  docker build -t tauhidhasansaa/noltra-ai:latest .
  docker push tauhidhasansaa/noltra-ai:latest
  # on the server
  docker compose pull && docker compose up -d
  ```
- **Local dev:** don't run the Docker container and `python main.py` on port
  8001 at the same time. Requests to `localhost:8001` go to the container.
- **Nginx:** no change needed. `NGINX_SETUP.md` already sets
  `proxy_buffering off` and a 300 s `proxy_read_timeout`, and the response
  carries `X-Accel-Buffering: no`.
- **New dependencies for file uploads:** `python-multipart`, `pypdf`, and
  `python-docx`, already in `pyproject.toml` and `uv.lock`, so the image rebuild
  picks them up. Streaming itself uses FastAPI's built-in SSE support (`fastapi.sse`).

---

## Other effect: faster multi-agent turns

Tool calls now run in a worker thread instead of on the server's event loop.
Before, the calendar and Meta tools made blocking HTTP calls that stalled the
whole server, so agents that were meant to run in parallel actually waited on each
other. They now really run in parallel, which shortens turns that use more than
one agent. This also applies to `POST /api/v1/agents/{agent_name}/run`.

---

## Code changes (for maintainers)

| File | Change |
| --- | --- |
| `app/routers/chat.py` | `/api/v1/chat` returns `EventSourceResponse`. Request validation moved into the `chat_turn` dependency so 400s are still JSON before the stream starts. The turn runs in a task feeding a queue, and is cancelled when the client disconnects |
| `src/attachments.py` (new) | Identifies uploaded files from their bytes, extracts PDF/DOCX text, and builds the model's content parts. The route reads the form in `chat_turn`, so upload errors are JSON before the stream starts. Files travel on `RequestContext.attachments` to Laura and every delegated agent |
| `src/activity.py` (new) | `EventSink` type, `activity()` event builder, user-facing labels for every tool |
| `src/llm.py` | `OpenAIChatClient.stream_complete()` streams text and reassembles streamed tool calls. `run_tool_use_loop(..., on_event=)` reports `model_turn` / `text_delta` / `text_reset`; without `on_event` it behaves exactly as before |
| `src/orchestrator.py` | `handle_user_input(..., on_event=)` emits `planning`, `delegating`, `agent_finished`, `reviewing` and passes summary text through |
| `src/agents.py` | `AgentRunner.run(..., on_event=)` emits `tool_started` / `tool_finished` and runs tools via `asyncio.to_thread` |
| `src/tools/base.py` | `ToolRegistry.invoke_logged()` returns the call's own log entry, which is safe when calls run concurrently in threads. `invoke()` is unchanged for existing callers |
| `tests/test_chat_stream.py` (new), `tests/conftest.py`, `tests/test_api.py`, `tests/test_llm_client.py`, `tests/fakes.py` | Stream event order, summary streaming and reset, errors before/after the stream starts, OpenAI chunk reassembly |
| `API_REFERENCE.md`, `AI_SERVICE_ROUTES_API.md` | `/api/v1/chat` docs updated for the streamed response |
| `stream_test.html` (new) | Browser page for manual testing |
