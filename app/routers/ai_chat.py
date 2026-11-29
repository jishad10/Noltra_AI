"""`POST /api/v1/ai/chat` - the one chat API (Main Backend -> AI Backend).

One structured chat engine (src/chat_turn.py) behind two transports:

- `Accept: text/event-stream` -> Server-Sent Events: `activity`, `text_delta`
  (the reply while the model is still writing it), `text_reset`, a `: ping`
  comment at least every 15s, then exactly one terminal `result` (the complete
  `AiChatTurnResponse`) or `error`.
- anything else -> the raw JSON `AiChatTurnResponse`, as before.

And two request bodies:

- `application/json` -> the `AiChatTurnRequest`;
- `multipart/form-data` -> the same request, one form field per top-level
  property (objects and arrays JSON-encoded), plus repeated `files` parts.

Everything that can be rejected - the service secret, the request, the files,
an idempotency conflict - is rejected as a bounded JSON error before any stream
starts. Idempotency is shared by both transports: an identical replay returns
the stored response, a concurrent duplicate waits for the first, and a changed
input under the same key is a 409. A client that disconnects cancels the turn,
and nothing partial is stored.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any, Callable

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from src.attachments import SUPPORTED_FILES, AttachmentError, read_attachment
from src.briefing_idempotency import IdempotencyStoreUnavailable
from src.chat_business import requester_token
from src.chat_turn import ChatTurnError, chat_fingerprint, run_chat_turn
from src.config import settings
from src.reply_format import to_html
from src.types import Attachment

from ..auth import ai_service_secret_scheme
from ..deps import get_backend_context_client, get_chat_history_loader, get_chat_store, get_llm_client
from ..schemas import AiChatTurnRequest, AiChatTurnResponse, ChatErrorOut

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.25
_PING_SECONDS = 15.0
_JSON_FIELDS = ("requester", "conversation", "message", "recentMessages", "historyPage", "pendingDrafts", "context")
# Form fields carry the whole conversation (up to 200 messages of 20k characters).
_MAX_FIELD_BYTES = 10 * 1024 * 1024
_SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}
_UPLOAD_CODES = {413: "UPLOAD_TOO_LARGE", 415: "UNSUPPORTED_FILE_TYPE", 422: "INVALID_ATTACHMENT"}


def _error(exc: ChatTurnError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.body())


def _invalid(errors: list[dict[str, Any]]) -> ChatTurnError:
    """Only the location and kind of each error - never submitted values, which may
    be private message text."""
    parts = [f"{'.'.join(str(p) for p in err.get('loc', ()) if p != 'body') or 'body'}: {err.get('msg', 'invalid')}" for err in errors[:5]]
    return ChatTurnError(400, "INVALID_CHAT_REQUEST", f"The chat turn request is invalid: {'; '.join(parts)}"[:1000], False)


class _ChatRoute(APIRoute):
    """Every failure before a stream starts is a bounded `{code, message, retryable}`
    body. An invalid request is a terminal 400 (FastAPI's default is 422, which
    the contract reserves for valid-but-unprocessable turns)."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def route_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                return _error(_invalid(list(exc.errors())))
            except ChatTurnError as exc:
                return _error(exc)

        return route_handler


def _store_unavailable() -> ChatTurnError:
    return ChatTurnError(503, "IDEMPOTENCY_UNAVAILABLE", "The chat turn could not be recorded. Retry the request.", True)


def require_chat_service_secret(secret: str | None = Depends(ai_service_secret_scheme)) -> None:
    configured = settings.ai_actions_shared_secret
    if not configured or not secret or not hmac.compare_digest(secret.encode(), configured.encode()):
        raise ChatTurnError(401, "UNAUTHORIZED", "Missing or invalid x-ai-actions-secret header.", False)


# ---------------------------------------------------------------------------
# Request: JSON or multipart -> AiChatTurnRequest (+ files)
# ---------------------------------------------------------------------------


def _validated(body: Any) -> AiChatTurnRequest:
    try:
        return AiChatTurnRequest.model_validate(body)
    except ValidationError as exc:
        raise _invalid(exc.errors(include_url=False)) from exc


async def _read_files(uploads: list[tuple[str | None, bytes]]) -> tuple[tuple[Attachment, ...], list[dict[str, Any]]]:
    if len(uploads) > settings.chat_max_attachments:
        raise ChatTurnError(413, "UPLOAD_TOO_LARGE", f"At most {settings.chat_max_attachments} files can be attached.", False)
    if sum(len(data) for _, data in uploads) > settings.chat_max_upload_bytes:
        limit_mb = settings.chat_max_upload_bytes // (1024 * 1024)
        raise ChatTurnError(413, "UPLOAD_TOO_LARGE", f"The files are too large. The limit is {limit_mb} MB in total.", False)
    attachments: list[Attachment] = []
    fingerprints: list[dict[str, Any]] = []
    for filename, data in uploads:
        try:
            attachment = await asyncio.to_thread(read_attachment, filename, data)
        except AttachmentError as exc:
            raise ChatTurnError(exc.status, _UPLOAD_CODES.get(exc.status, "INVALID_ATTACHMENT"), exc.message, False) from exc
        attachments.append(attachment)
        fingerprints.append({"sha256": hashlib.sha256(data).hexdigest(), "name": attachment.filename, "size": len(data)})
    return tuple(attachments), fingerprints


async def _read_turn(request: Request) -> tuple[AiChatTurnRequest, tuple[Attachment, ...], list[dict[str, Any]]]:
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        try:
            return _validated(json.loads(await request.body())), (), []
        except json.JSONDecodeError as exc:
            raise ChatTurnError(400, "INVALID_CHAT_REQUEST", "The chat turn request is not valid JSON.", False) from exc

    length = request.headers.get("content-length")
    if settings.chat_require_content_length and (length is None or not length.isdigit()):
        # Without a declared size an oversized upload could only be refused after reading it.
        raise ChatTurnError(411, "LENGTH_REQUIRED", "A multipart chat request must send a Content-Length header.", False)
    if length is not None and length.isdigit() and int(length) > settings.chat_max_upload_bytes + _MAX_FIELD_BYTES:
        limit_mb = settings.chat_max_upload_bytes // (1024 * 1024)
        raise ChatTurnError(413, "UPLOAD_TOO_LARGE", f"The upload is too large. The limit is {limit_mb} MB of files.", False)
    try:
        form_cm = request.form(max_files=settings.chat_max_attachments + 1, max_fields=50, max_part_size=_MAX_FIELD_BYTES)
        async with form_cm as form:
            uploads = [(value.filename, await value.read()) for _, value in form.multi_items() if isinstance(value, UploadFile)]
            fields = {key: value for key, value in form.multi_items() if isinstance(value, str)}
    except ChatTurnError:
        raise
    except Exception as exc:  # noqa: BLE001 - malformed or over-limit multipart body
        raise ChatTurnError(400, "INVALID_CHAT_REQUEST", "The multipart chat request could not be read.", False) from exc

    body: dict[str, Any] = {}
    for key, value in fields.items():
        if key in _JSON_FIELDS:
            try:
                body[key] = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ChatTurnError(400, "INVALID_CHAT_REQUEST", f"The multipart field '{key}' is not valid JSON.", False) from exc
        else:
            body[key] = value
    payload = _validated(body)
    # An empty browser file input submits a nameless, zero-byte part.
    attachments, fingerprints = await _read_files([(name, data) for name, data in uploads if name or data])
    return payload, attachments, fingerprints


# ---------------------------------------------------------------------------
# One turn: claim, run, store (shared by both transports)
# ---------------------------------------------------------------------------


class _Turn:
    def __init__(
        self,
        payload: AiChatTurnRequest,
        attachments: tuple[Attachment, ...],
        fingerprints: list[dict[str, Any]],
        store: Any,
        access_token: str | None = None,
    ) -> None:
        self.request = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
        # The organizer's verified token (if Main Backend forwarded one): only the
        # business-data lookups use it. Not stored, not logged, not fingerprinted.
        self.access_token = access_token
        # The specialist agents Laura may delegate to (only with the organizer's token).
        self.agent_runner: Any = None
        self.attachments = attachments
        self.key = f"{payload.organization_id}:{payload.idempotency_key}"
        self.fingerprint = chat_fingerprint(self.request, fingerprints)
        self.owner = uuid.uuid4().hex
        self.store = store
        # Identifiers only: message text, files and history are private and never logged.
        self.log_ctx = {"turnId": payload.turn_id, "organizationId": payload.organization_id, "conversationId": payload.conversation.id}

    async def claim(self) -> Any:
        try:
            claim = await asyncio.to_thread(self.store.claim, self.key, self.fingerprint, self.owner)
        except IdempotencyStoreUnavailable as exc:
            raise _store_unavailable() from exc
        if claim.state == "CONFLICT":
            raise ChatTurnError(409, "IDEMPOTENCY_CONFLICT", "idempotencyKey was already used with a different chat turn.", False)
        return claim

    async def result(self, first_claim: Any, llm_client: Any, history_loader: Any, context_client: Any, on_event: Any = None) -> dict[str, Any]:
        """The stored response for this turn: replayed, awaited from a concurrent
        duplicate, or produced now. Raises ChatTurnError."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + settings.chat_wait_seconds
        claim = first_claim
        while claim.state != "CLAIMED":
            if claim.state == "DONE":
                logger.info("Chat turn replayed: %s", self.log_ctx)
                return claim.response
            if loop.time() >= deadline:
                raise ChatTurnError(408, "CHAT_TIMEOUT", "A duplicate request for this chat turn is still being processed.", True)
            await asyncio.sleep(_POLL_SECONDS)
            claim = await self.claim()

        completed = False
        try:
            if llm_client is None or not getattr(llm_client, "configured", True):
                raise ChatTurnError(503, "MODEL_UNAVAILABLE", "The chat model is not configured.", True)
            try:
                response = await run_chat_turn(
                    self.request,
                    llm_client,
                    timeout=settings.chat_llm_timeout_seconds,
                    history_loader=history_loader,
                    context_client=context_client,
                    attachments=self.attachments,
                    on_event=on_event,
                    access_token=self.access_token,
                    agent_runner=self.agent_runner,
                )
                AiChatTurnResponse.model_validate(response)
            except ChatTurnError:
                raise
            except ValidationError as exc:
                logger.error("Chat turn failed response validation: %s problems=%s", self.log_ctx, [e.get("loc") for e in exc.errors()[:10]])
                raise ChatTurnError(422, "CHAT_RESULT_INVALID", "The chat turn result failed contract validation.", False) from exc
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Chat turn failed: %s", self.log_ctx)
                raise ChatTurnError(500, "INTERNAL_ERROR", "The chat turn could not be processed.", True) from exc
            try:
                stored = await asyncio.to_thread(self.store.complete, self.key, self.owner, response)
            except IdempotencyStoreUnavailable as exc:
                raise _store_unavailable() from exc
            completed = True
        finally:
            if not completed:
                # Cancelled or failed: release the claim so a retry can run; store nothing.
                await asyncio.shield(asyncio.to_thread(self.store.release, self.key, self.owner))
        logger.info("Chat turn answered: %s result=%s", self.log_ctx, stored["result"]["type"])
        return stored


# ---------------------------------------------------------------------------
# Server-Sent Events
# ---------------------------------------------------------------------------


def _present(response: dict[str, Any]) -> dict[str, Any]:
    """The response as sent: `reply.content` as a safe HTML fragment (or text,
    per CHAT_REPLY_FORMAT). Everything else is unchanged. The stored response
    stays plain text, so a replay is rendered the same way."""
    if settings.chat_reply_format != "html":
        return response
    return {**response, "reply": {**response["reply"], "content": to_html(response["reply"]["content"])}}


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _text_chunks(text: str, words: int = 6) -> list[str]:
    parts = text.split(" ")
    return [" ".join(parts[i:i + words]) + (" " if i + words < len(parts) else "") for i in range(0, len(parts), words)]


def _stream(turn: _Turn, first_claim: Any, llm_client: Any, history_loader: Any, context_client: Any) -> AsyncIterator[str]:
    async def events() -> AsyncIterator[str]:
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        shown: list[str] = []  # streamed text the client shows since its last text_reset

        async def on_event(event: str, data: dict[str, Any]) -> None:
            if event == "text_delta":
                shown.append(data["text"])
            elif event == "text_reset":
                shown.clear()
            await queue.put(_sse(event, data))

        async def work() -> None:
            try:
                stored = await turn.result(first_claim, llm_client, history_loader, context_client, on_event)
                # The final reply is authoritative. If the live text is its beginning,
                # send the rest; otherwise withdraw it and send the final reply. Either
                # way the text shown when `result` arrives is exactly `reply.content`.
                final, current = stored["reply"]["content"], "".join(shown)
                if not final.startswith(current):
                    await on_event("text_reset", {})
                    current = ""
                if rest := final[len(current):]:
                    for chunk in _text_chunks(rest):
                        await on_event("text_delta", {"text": chunk})
                await queue.put(_sse("result", _present(stored)))
            except ChatTurnError as exc:
                await queue.put(_sse("error", {**exc.body(), "detail": exc.message}))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Streamed chat turn failed: %s", turn.log_ctx)
                error = ChatTurnError(500, "INTERNAL_ERROR", "The chat turn could not be processed.", True)
                await queue.put(_sse("error", {**error.body(), "detail": error.message}))
            finally:
                await queue.put(None)

        task = asyncio.create_task(work())
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=_PING_SECONDS)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if item is None:
                    return
                yield item
        finally:
            # The client disconnected (or the turn ended): stop spending model and
            # lookup calls on an answer nobody will read. Nothing partial is stored.
            task.cancel()

    return events()


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1", tags=["main backend contract"], route_class=_ChatRoute)

_ERRORS = {
    400: "Invalid request, multipart field, or JSON",
    401: "Missing or invalid shared secret",
    408: "Processing timeout (retryable)",
    409: "idempotencyKey reused with a different chat turn",
    411: "Multipart request without a Content-Length header",
    413: "Too many files, or files too large",
    415: "Unsupported file type",
    422: "Unreadable file, or no valid result could be produced safely",
    429: "Model rate limited (retryable)",
    500: "Internal error (retryable)",
    503: "Model or idempotency store unavailable (retryable)",
}

_REQUEST_BODY = {
    "required": True,
    "content": {
        "application/json": {"schema": {"$ref": "#/components/schemas/AiChatTurnRequest"}},
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "description": "The same AiChatTurnRequest: one field per top-level property, objects and arrays JSON-encoded, plus files.",
                "properties": {
                    **{name: {"type": "string"} for name in ("schemaVersion", "turnId", "idempotencyKey", "organizationId")},
                    **{name: {"type": "string", "description": "JSON-encoded"} for name in _JSON_FIELDS},
                    "files": {
                        "type": "array",
                        "items": {"type": "string", "format": "binary"},
                        "description": f"Up to {settings.chat_max_attachments} files, {settings.chat_max_upload_bytes // (1024 * 1024)} MB in total: {SUPPORTED_FILES}.",
                    },
                },
            }
        },
    },
}


@router.post(
    "/ai/chat",
    response_model=AiChatTurnResponse,
    dependencies=[Depends(require_chat_service_secret)],
    summary="Answer one organizer chat turn, as JSON or a Server-Sent Events stream",
    responses={
        200: {
            "description": "JSON: the `AiChatTurnResponse`. With `Accept: text/event-stream`: `activity`, `text_delta` and "
            "`text_reset` events, `: ping` comments, then one `result` (the `AiChatTurnResponse`) or `error` "
            "(`{code, message, retryable, detail}`).",
            "content": {"text/event-stream": {}},
        },
        **{status: {"model": ChatErrorOut, "description": description} for status, description in _ERRORS.items()},
    },
    openapi_extra={"requestBody": _REQUEST_BODY},
)
async def chat_turn(
    request: Request,
    llm_client=Depends(get_llm_client),
    store=Depends(get_chat_store),
    history_loader=Depends(get_chat_history_loader),
    context_client=Depends(get_backend_context_client),
) -> Response:
    """Answers with a reply plus one `MESSAGE`, `CLARIFICATION`, `TASK_PROPOSAL`,
    `MEETING_PROPOSAL`, or `CRM_RECORD_UPDATE_PROPOSAL`. Never creates a task or
    meeting, never changes a CRM record, and never writes to Main Backend. With
    `requester.userId` it reads the organization's customers, calendar and
    connected CRM through Main Backend's internal routes to ground the answer.
    With the organizer's own `Authorization: Bearer` token (forwarded by Main
    Backend on the streamed transport, and verified to belong to `requester`) it
    also reads their dashboards - ROI, tasks, AI workforce, CRM revenue - through
    Main Backend's existing organizer routes, read-only, for that turn."""
    payload, attachments, fingerprints = await _read_turn(request)
    turn = _Turn(payload, attachments, fingerprints, store)
    turn.access_token = requester_token(turn.request, request.headers.get("authorization"))
    turn.agent_runner = getattr(getattr(request.app.state, "noltra", None), "runner", None)
    first_claim = await turn.claim()  # a 409 is a JSON error, before any stream starts

    if "text/event-stream" in request.headers.get("accept", "").lower():
        return StreamingResponse(
            _stream(turn, first_claim, llm_client, history_loader, context_client),
            media_type="text/event-stream; charset=utf-8",
            headers=_SSE_HEADERS,
        )
    return JSONResponse(_present(await turn.result(first_claim, llm_client, history_loader, context_client)))


def publish_request_schema(app: Any) -> None:
    """The route reads its body itself (JSON or multipart), so FastAPI does not see
    the request model. Add it to the OpenAPI components the request body references."""
    build = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = build()
        model = AiChatTurnRequest.model_json_schema(by_alias=True, ref_template="#/components/schemas/{model}")
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        for name, definition in model.pop("$defs", {}).items():
            components.setdefault(name, definition)
        components.setdefault("AiChatTurnRequest", model)
        return schema

    app.openapi = openapi
