# `POST /api/v1/chat`: file uploads

Users can now attach PDF, Word (DOCX), and image files to a chat message.

**The URL, auth, streamed response, and final `result` are all unchanged.** Plain
JSON requests still work as before, so only send the new format when there are
files to attach.

---

## Request

```http
POST /api/v1/chat
Authorization: Bearer <access_token>
Content-Type: multipart/form-data
```

| Form field | Required | Description |
| --- | --- | --- |
| `files` | No | The files to attach. Repeat the field to send several |
| `message` | Only if no files are attached | The user's message. Without one, the AI is asked to review the files |
| `agent` | No | Agent id or persona name, e.g. `Stitch`. Same as the JSON field |
| `allowed_agents` | No | Limits which agents can be used. Repeat the field for each agent. Same as the JSON field |

### File rules

| Rule | Limit |
| --- | --- |
| Supported types | PDF, DOCX, PNG, JPEG, WEBP, GIF |
| Files per request | 5 |
| Total request size | 20 MB |
| Text read per PDF or DOCX | First 50,000 characters |

The type is detected from the file's contents, not its name. Legacy `.doc` files
are not supported.

---

## Examples

### JavaScript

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

### curl

```bash
curl -N -X POST http://localhost:8001/api/v1/chat \
  -H "Authorization: Bearer $TOKEN" \
  -F "message=What is the invoice total?" \
  -F "files=@invoice.pdf" \
  -F "files=@photo.png"
```

---

## Response

Unchanged. It is the same Server-Sent Events stream as a JSON request:

| Event | Meaning |
| --- | --- |
| `activity` | A progress step, e.g. "Handing this to Stitch" |
| `text_delta` | The next piece of the summary. Append it to the text shown so far |
| `text_reset` | Clear the summary text shown so far |
| `result` | The final response: `request_id`, `summary`, `agent_results`, `pending_confirmations`, `clarifying_question` |
| `error` | The turn failed: `{status, detail}` |

See `CHAT_STREAMING_API.md` for how to read the stream.

---

## Errors

These come back as normal JSON, before the stream starts:

| Status | When |
| --- | --- |
| `400` | More than 5 files, a malformed upload, or an unknown agent |
| `401` | Missing or invalid token |
| `411` | The upload has no `Content-Length` header |
| `413` | The upload is over 20 MB |
| `415` | A file is not a supported type |
| `422` | No message or files, or a file is empty, damaged, password-protected, or has no readable text |

---

## Good to know

- **Files last for one message.** They are not saved, so attach them again to ask a
  follow-up question about the same file.
- **Large files are slower and cost more.** The AI and every agent it delegates to
  receive the files on each of their model calls.
- **Scanned PDFs and images need a capable model.** They are sent to the model
  directly, so `OPENAI_MODEL` must support image and PDF input.
- **DOCX headers, footers, and embedded images are not read**, only paragraphs and
  tables.
- **Swagger `/docs` shows the response all at once.** To watch it stream, use
  `stream_test.html` or `curl -N`.
- **Deployment:** rebuild the Docker image, because uploads add three new libraries.
  If you raise the 20 MB limit (`CHAT_MAX_UPLOAD_BYTES`), also raise
  `client_max_body_size` in nginx.
