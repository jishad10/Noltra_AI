"""POST /api/v1/ai/chat - the one chat API: transports, files, CRM updates.

Covers the Unified Structured Chat Streaming handoff: JSON and Server-Sent
Events from the same engine, multipart file uploads, CRM record update
proposals, the optional customerId, and Main Backend's response limits.
"""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from docx import Document
from pypdf import PdfWriter

from app.deps import get_backend_context_client
from app.main import app
from app.routers import ai_chat as ai_chat_router
from src.attachments import AttachmentError, read_attachment
from src.backend_context import BackendContextError
from src.config import settings
from src.llm import LLMRateLimitError, LLMTurn

from .conftest import sse_events
from .fakes import ScriptedLLM, tool_call
from .test_ai_chat import SECRET, URL, Service, _ok, _request, _turn
from .test_chat_lookups import AMIT, CRM_QUESTION, REQUESTER, FakeContext

SSE = {**SECRET, "accept": "text/event-stream"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def text_pdf(text: str = "Invoice total is 4200 dollars") -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    body = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += b"%d 0 obj\n%s\nendobj\n" % (number, obj)
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        body += b"%010d 00000 n \n" % offset
    return body + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)


def encrypted_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("pw")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def docx(text: str = "Quarterly plan for Acme") -> bytes:
    document = Document()
    document.add_paragraph(text)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


class CrmContext(FakeContext):
    """FakeContext plus the connected-CRM routes (HubSpot deals)."""

    def __init__(self, *, schema_error: int | None = None, record: dict | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.schema_error = schema_error
        self.record = record if record is not None else {
            "externalId": "d-77", "providerUpdatedAt": "2026-11-12T08:00:00.000Z",
            "properties": {"dealname": "Acme renewal", "amount": "1000", "dealstage": "appointmentscheduled"},
        }

    async def crm_objects(self, org, requester, provider):
        self.calls.append(("crm_objects", provider))
        return {"provider": provider, "objects": [{"objectType": "deals", "label": "Deals", "updateable": True}]}

    async def crm_schema(self, org, requester, provider, object_type):
        self.calls.append(("crm_schema", provider, object_type, requester))
        if self.schema_error:
            raise BackendContextError(self.schema_error, "denied")
        return {"objectType": object_type, "updateable": True, "fields": [
            {"name": "amount", "label": "Amount", "dataType": "NUMBER", "updateable": True, "options": []},
            {"name": "dealstage", "label": "Deal Stage", "dataType": "ENUMERATION", "updateable": True,
             "options": [{"label": "Appointment Scheduled", "value": "appointmentscheduled"}, {"label": "Closed Won", "value": "closedwon"}]},
            {"name": "dealname", "label": "Deal Name", "dataType": "STRING", "updateable": True, "options": []},
            {"name": "hs_object_id", "label": "Record ID", "dataType": "NUMBER", "updateable": False, "options": []},
            # Like HubSpot's live deal schema: stages live on pipelines, so no options are listed.
            {"name": "pipeline", "label": "Pipeline", "dataType": "ENUMERATION", "updateable": True, "options": []},
        ]}

    async def crm_records(self, org, provider, object_type, *, page=1, limit=20, external_id=None):
        self.calls.append(("crm_records", provider, object_type, external_id))
        items = [self.record] if self.record and (external_id in (None, self.record["externalId"])) else []
        return {"items": items, "pagination": {"page": page, "limit": limit, "total": len(items), "pages": 1}}


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    svc = Service(tmp_path)
    svc.context = CrmContext()
    app.dependency_overrides[get_backend_context_client] = lambda: svc.context
    yield svc
    app.dependency_overrides.clear()


def _stream(service: Service, body: dict, headers: dict | None = None) -> tuple[object, list[tuple[str, dict]]]:
    response = service.client.post(URL, headers=headers or SSE, json=body)
    return response, sse_events(response.text) if response.headers.get("content-type", "").startswith("text/event-stream") else []


def _multipart(service: Service, body: dict, files: list, headers: dict | None = None):
    form = {key: value if isinstance(value, str) else json.dumps(value) for key, value in body.items()}
    return service.client.post(URL, headers=headers or SECRET, data=form, files=files)


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


def test_json_without_sse_accept_is_unchanged(service):
    response = service.post(_request("Good morning"))

    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["result"] == {"type": "MESSAGE"}


def test_sse_streams_progress_then_exactly_one_result(service):
    response, events = _stream(service, _request("Good morning"))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
    names = [name for name, _ in events]
    assert names[0] == "activity" and names[-1] == "result"
    assert names.count("result") == 1 and "error" not in names
    stages = [data["stage"] for name, data in events if name == "activity"]
    assert stages[0] == "planning" and stages[-1] == "reviewing"
    activity = next(data for name, data in events if name == "activity")
    assert activity["agent"] == "chief_of_staff" and activity["agent_display_name"] == "Laura"
    final = events[-1][1]
    assert "".join(data["text"] for name, data in events if name == "text_delta") == final["reply"]["content"]
    assert final["reply"]["agent"] == {"id": "6aa51d409e98784ad526525a", "name": "Laura", "type": "CHIEF_OF_STAFF"}


def test_sse_and_json_share_idempotency(service):
    _, events = _stream(service, _request("Good morning"))
    replay = service.post(_request("Good morning"))

    assert replay.json() == events[-1][1]
    assert len(service.llm.calls) == 1  # one model execution for both transports


def test_sse_replay_streams_the_stored_result(service):
    first = _ok(service, _request("Good morning"))
    _, events = _stream(service, _request("Good morning"))

    assert events[-1] == ("result", first)
    assert len(service.llm.calls) == 1


def test_idempotency_conflict_is_json_before_the_stream(service):
    _ok(service, _request("Good morning"))
    response, _ = _stream(service, _request("Something else"))

    assert response.status_code == 409
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize("headers", [{"accept": "text/event-stream"}, {**SSE, "x-ai-actions-secret": "wrong"}])
def test_bad_secret_is_json_401_even_for_sse(service, headers):
    response = service.client.post(URL, headers=headers, json=_request())

    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")


def test_invalid_request_is_json_400_before_the_stream(service):
    response, _ = _stream(service, {**_request(), "context": {}})

    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_CHAT_REQUEST"


def test_model_failure_after_the_stream_starts_is_one_error_event(service):
    class RateLimited:
        async def complete(self, **_kwargs):
            raise LLMRateLimitError("slow down")

    service.llm = RateLimited()
    response, events = _stream(service, _request("Good morning"))

    assert response.status_code == 200
    assert events[-1][0] == "error"
    assert [name for name, _ in events].count("error") == 1 and "result" not in [name for name, _ in events]
    assert events[-1][1] == {"code": "RATE_LIMITED", "message": "The chat model is rate limited.", "retryable": True, "detail": "The chat model is rate limited."}
    # Nothing was stored: the retry runs the model again.
    service.llm = ScriptedLLM([_turn()])
    assert service.post(_request("Good morning")).status_code == 200


def test_idle_stream_sends_keep_alive_pings(service, monkeypatch):
    monkeypatch.setattr(ai_chat_router, "_PING_SECONDS", 0.05)

    class Slow:
        async def complete(self, **_kwargs):
            await asyncio.sleep(0.3)
            return _turn()

    service.llm = Slow()
    response = service.client.post(URL, headers=SSE, json=_request("Good morning"))

    assert ": ping\n\n" in response.text
    assert sse_events(response.text)[-1][0] == "result"


async def test_client_disconnect_cancels_the_turn_and_stores_nothing(service):
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Hanging:
        configured = True

        async def complete(self, **_kwargs):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    payload = ai_chat_router.AiChatTurnRequest.model_validate(_request("Good morning"))
    turn = ai_chat_router._Turn(payload, (), [], service.store)
    first = await turn.claim()
    stream = ai_chat_router._stream(turn, first, Hanging(), None, None)
    assert (await stream.__anext__()).startswith("event: activity")
    await asyncio.wait_for(started.wait(), 2)
    await stream.aclose()  # what Starlette does when the client goes away
    await asyncio.wait_for(cancelled.wait(), 2)
    await asyncio.sleep(0.05)

    again = await ai_chat_router._Turn(payload, (), [], service.store).claim()
    assert again.state == "CLAIMED"  # released, nothing partial stored


# ---------------------------------------------------------------------------
# Multipart and files
# ---------------------------------------------------------------------------


def test_multipart_is_the_same_request_and_files_reach_the_model(service):
    service.llm = ScriptedLLM([_turn(reply="The invoice total is 4200 dollars.")])
    response = _multipart(service, _request("Review this file"), [
        ("files", ("invoice.pdf", text_pdf(), "application/pdf")),
        ("files", ("plan.docx", docx(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
        ("files", ("chart.png", PNG, "image/png")),
    ])

    assert response.status_code == 200, response.text
    assert response.json()["reply"]["content"] == "The invoice total is 4200 dollars."
    current = service.llm.calls[0]["messages"][-1]
    assert current["role"] == "user" and isinstance(current["content"], list)
    text = json.dumps(current["content"])
    assert "Review this file" in text and "Invoice total is 4200 dollars" in text and "Quarterly plan for Acme" in text
    assert any(part.get("type") == "image_url" for part in current["content"])


def test_multipart_with_sse_streams_and_reports_reading_files(service):
    form = {key: value if isinstance(value, str) else json.dumps(value) for key, value in _request("Review this file").items()}
    response = service.client.post(URL, headers=SSE, data=form, files=[("files", ("invoice.pdf", text_pdf(), "application/pdf"))])

    events = sse_events(response.text)
    assert events[-1][0] == "result"
    assert any(name == "activity" and data["message"] == "Reading 1 attached file" for name, data in events)


def test_attachments_are_part_of_the_idempotency_fingerprint(service):
    body = _request("Review this file")
    assert _multipart(service, body, [("files", ("a.pdf", text_pdf("one"), "application/pdf"))]).status_code == 200
    assert _multipart(service, body, [("files", ("a.pdf", text_pdf("one"), "application/pdf"))]).status_code == 200
    changed = _multipart(service, body, [("files", ("a.pdf", text_pdf("two"), "application/pdf"))])

    assert changed.status_code == 409
    assert len(service.llm.calls) == 1


@pytest.mark.parametrize(
    ("name", "data", "status", "code"),
    [
        ("virus.exe", b"MZ\x90\x00 not a document", 415, "UNSUPPORTED_FILE_TYPE"),
        ("fake.pdf", b"this is not really a pdf", 415, "UNSUPPORTED_FILE_TYPE"),
        ("empty.pdf", b"", 422, "INVALID_ATTACHMENT"),
        ("broken.pdf", b"%PDF-1.4\nthis file is damaged", 422, "INVALID_ATTACHMENT"),
        ("secret.pdf", encrypted_pdf(), 422, "INVALID_ATTACHMENT"),
    ],
)
def test_unusable_files_fail_before_the_stream(service, name, data, status, code):
    form = {key: value if isinstance(value, str) else json.dumps(value) for key, value in _request("Read this").items()}
    response = service.client.post(URL, headers=SSE, data=form, files=[("files", (name, data or b"x" * 0, "application/pdf"))])

    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["code"] == code
    assert service.llm.calls == []


def test_too_many_files_is_413(service, monkeypatch):
    monkeypatch.setattr(settings, "chat_max_attachments", 2)
    response = _multipart(service, _request("Read these"), [("files", (f"{i}.png", PNG, "image/png")) for i in range(3)])

    assert response.status_code == 413
    assert response.json()["code"] == "UPLOAD_TOO_LARGE"


def test_oversized_files_are_413(service, monkeypatch):
    monkeypatch.setattr(settings, "chat_max_upload_bytes", 40)
    response = _multipart(service, _request("Read this"), [("files", ("big.png", PNG + b"\x00" * 64, "image/png"))])

    assert response.status_code == 413


def test_invalid_json_in_a_multipart_field_is_400(service):
    form = {key: value if isinstance(value, str) else json.dumps(value) for key, value in _request().items()}
    form["context"] = "{not json"
    response = service.client.post(URL, headers=SECRET, data=form, files=[("files", ("a.png", PNG, "image/png"))])

    assert response.status_code == 400
    assert "context" in response.json()["message"]


def test_attachment_parser_rejects_unsupported_types_directly():
    with pytest.raises(AttachmentError) as err:
        read_attachment("a.txt", b"hello")
    assert err.value.status == 415


def test_openapi_documents_both_request_formats_and_the_stream(service):
    spec = service.client.get("/openapi.json").json()
    operation = spec["paths"][URL]["post"]

    assert set(operation["requestBody"]["content"]) == {"application/json", "multipart/form-data"}
    assert "AiChatTurnRequest" in spec["components"]["schemas"]
    assert "text/event-stream" in operation["responses"]["200"]["content"]
    assert "/api/v1/chat" not in spec["paths"] and "/api/v1/ai/chief-of-staff/reply" not in spec["paths"]


# ---------------------------------------------------------------------------
# CRM record updates
# ---------------------------------------------------------------------------


def _crm_turn(**update) -> LLMTurn:
    return _turn("CRM_RECORD_UPDATE", "The CRM update is ready for your review.", "PROPOSAL",
                 crm_update={"provider": "HUBSPOT", "object_type": "deals", "external_id": "d-77", **update})


def _with_requester(content: str, **overrides) -> dict:
    return _request(content, requester=dict(REQUESTER), **overrides)


def test_crm_update_is_validated_against_the_live_schema_and_record(service):
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("find_crm_records", {"provider": "HUBSPOT", "object_type": "deals", "query": "acme"})]),
        _crm_turn(properties={"amount": "$1,250", "dealstage": "Closed Won", "dealname": "Acme renewal"}),
    ])

    body = _ok(service, _with_requester("Set the Acme renewal deal to closed won at 1250"))

    assert "acme renewal" in service.llm.calls[1]["messages"][-1]["content"].lower()  # the model saw the real record
    assert body["result"] == {
        "type": "CRM_RECORD_UPDATE_PROPOSAL",
        "draftId": "chat-draft-crm-6acc73f1c89621797405eb83",
        "proposal": {
            "provider": "HUBSPOT",
            "objectType": "deals",
            "externalId": "d-77",
            # dealname is unchanged, so it is not proposed; the stage label became its option value.
            "properties": {"amount": 1250, "dealstage": "closedwon"},
            "expectedProviderUpdatedAt": "2026-11-12T08:00:00.000Z",
        },
    }
    assert body["reply"]["content"] == "The CRM update is ready for your review."
    assert ("crm_records", "HUBSPOT", "deals", "d-77") in service.context.calls


def test_crm_update_with_unknown_or_read_only_fields_asks(service):
    service.llm = ScriptedLLM([_crm_turn(properties={"probability": 80, "hs_object_id": 5, "amount": "lots"})])

    result = _ok(service, _with_requester("Update the Acme deal"))["result"]

    assert result["type"] == "CLARIFICATION"
    assert result["draft"]["kind"] == "CRM_RECORD_UPDATE"
    assert [q["id"] for q in result["questions"]] == ["crm-field-probability", "crm-field-hs_object_id", "crm-value-amount"]


def test_crm_update_with_an_invalid_option_offers_the_real_options(service):
    service.llm = ScriptedLLM([_crm_turn(properties={"dealstage": "won it"})])

    [question] = _ok(service, _with_requester("Mark the Acme deal won"))["result"]["questions"]

    assert question["inputType"] == "choice"
    assert [o["value"] for o in question["options"]] == ["appointmentscheduled", "closedwon"]


def test_option_field_without_known_values_is_never_guessed(service):
    service.llm = ScriptedLLM([_crm_turn(properties={"amount": 1500, "pipeline": "Enterprise"})])

    body = _ok(service, _with_requester("Set the Acme deal to 1500 in the Enterprise pipeline"))

    assert body["result"]["type"] == "CRM_RECORD_UPDATE_PROPOSAL"
    assert body["result"]["proposal"]["properties"] == {"amount": 1500}
    assert body["reply"]["content"] == (
        "The CRM update proposal is ready for your review.\n\n"
        "I left out Pipeline: Noltra doesn't provide its allowed values yet, so I can't set it safely. You can change it directly in HubSpot."
    )


def test_only_an_unverifiable_option_field_is_a_plain_message(service):
    service.llm = ScriptedLLM([_crm_turn(properties={"pipeline": "Enterprise"})])

    body = _ok(service, _with_requester("Move the Acme deal to the Enterprise pipeline"))

    assert body["result"] == {"type": "MESSAGE"}
    assert body["reply"]["content"].startswith("I left out Pipeline")


def test_crm_record_that_does_not_exist_is_asked_for(service):
    service.context.record = None
    service.llm = ScriptedLLM([_crm_turn(properties={"amount": 5})])

    result = _ok(service, _with_requester("Set the deal amount to 5"))["result"]

    assert result["type"] == "CLARIFICATION"
    assert [q["field"] for q in result["questions"]] == ["externalId"]
    assert "externalId" not in result["draft"]["payload"]


def test_crm_without_permission_is_a_plain_message(service):
    service.context.schema_error = 403
    service.llm = ScriptedLLM([_crm_turn(properties={"amount": 5})])

    body = _ok(service, _with_requester("Set the deal amount to 5"))

    assert body["result"] == {"type": "MESSAGE"}
    assert "doesn't allow me to read deals" in body["reply"]["content"]


def test_crm_update_that_changes_nothing_is_a_message(service):
    service.llm = ScriptedLLM([_crm_turn(properties={"amount": 1000})])

    body = _ok(service, _with_requester("Set the Acme amount to 1000"))

    assert body["result"] == {"type": "MESSAGE"}
    assert "already has those values" in body["reply"]["content"]


def test_crm_update_continues_its_pending_draft(service):
    draft = {"id": "chat-draft-crm-1", "kind": "CRM_RECORD_UPDATE", "status": "NEEDS_CLARIFICATION", "revision": 1,
             "payload": {"provider": "HUBSPOT", "objectType": "deals", "externalId": "d-77"},
             "questions": [{"id": "crm-properties", "field": "properties", "question": "What should be changed on this record?"}]}
    service.llm = ScriptedLLM([_turn("CRM_RECORD_UPDATE", "Ready.", "PROPOSAL", draft_ref="chat-draft-crm-1", crm_update={"properties": {"amount": 2000}})])

    result = _ok(service, _with_requester("The amount should be 2000", pendingDrafts=[draft]))["result"]

    assert result["type"] == "CRM_RECORD_UPDATE_PROPOSAL"
    assert result["draftId"] == "chat-draft-crm-1"
    assert result["proposal"]["properties"] == {"amount": 2000}


def test_crm_update_is_not_offered_without_lookups(service):
    service.llm = ScriptedLLM([_turn()])
    _ok(service, _request("Good morning"))

    assert "CRM_RECORD_UPDATE" not in json.dumps(service.llm.calls[0]["tools"])


# ---------------------------------------------------------------------------
# customerId and Main Backend's limits
# ---------------------------------------------------------------------------


def _confirmed_task_turn() -> tuple[LLMTurn, dict]:
    draft = {"id": "chat-draft-task-1", "kind": "TASK", "status": "NEEDS_CLARIFICATION", "revision": 1,
             "payload": {"title": "Prepare proposal for Amit"},
             "questions": [{"id": "customer-crm-amit", "field": "customer", "question": "I found Amit Rahman (CTO, Acme Ltd., amit@acme.com) in your CRM. Is this the Amit you mean?"}]}
    turn = _turn("TASK", "The task proposal is ready for your review.", "PROPOSAL", draft_ref="chat-draft-task-1",
                 task={"title": "Prepare proposal for Amit"}, customer_mentions=["Amit"], confirmed_customers=["amit@acme.com"])
    return turn, draft


def test_customer_id_is_sent_only_when_enabled(service, monkeypatch):
    amit = {**AMIT, "id": "6af40fef9ff07abe4d79f244"}
    service.context.customers = {"amit@acme.com": [amit], "amit": [amit]}
    turn, draft = _confirmed_task_turn()

    service.llm = ScriptedLLM([turn])
    off = _ok(service, _with_requester("Yes", pendingDrafts=[draft]))["result"]["proposal"]
    assert "customerId" not in off

    monkeypatch.setattr(settings, "chat_emit_customer_id", True)
    service.llm = ScriptedLLM([turn])
    on = _ok(service, _with_requester("Yes", pendingDrafts=[draft], idempotencyKey="second-turn"))["result"]["proposal"]
    assert on["customerId"] == "6af40fef9ff07abe4d79f244"


def test_customer_id_is_never_a_non_backend_id(service, monkeypatch):
    monkeypatch.setattr(settings, "chat_emit_customer_id", True)
    service.context.customers = {"amit@acme.com": [AMIT], "amit": [AMIT]}  # id "c1" is not a Main Backend id
    turn, draft = _confirmed_task_turn()
    service.llm = ScriptedLLM([turn])

    assert "customerId" not in _ok(service, _with_requester("Yes", pendingDrafts=[draft]))["result"]["proposal"]


def test_questions_and_options_stay_within_main_backend_limits(service):
    names = [f"Person {chr(65 + i)}" for i in range(14)]
    service.llm = ScriptedLLM([_turn("MEETING", "Details?", "CLARIFICATION", meeting={"title": "Big meeting", "invitees_without_email": names})])

    result = _ok(service, _with_requester("Meet with everyone"))["result"]

    assert len(result["questions"]) == 10
    assert CRM_QUESTION  # imported fixture data stays in sync with test_chat_lookups


def test_empty_crm_update_without_a_draft_is_a_message(service):
    service.llm = ScriptedLLM([_turn("CRM_RECORD_UPDATE", "Which of the two Acme deals do you mean: $1,000 or $5,000?", "MESSAGE", crm_update={})])

    body = _ok(service, _with_requester("Update the Acme deal amount to 1500"))

    assert body["result"] == {"type": "MESSAGE"}
    assert body["reply"]["content"] == "Which of the two Acme deals do you mean: $1,000 or $5,000?"


def test_a_reply_that_only_promises_a_lookup_is_sent_back(service):
    service.llm = ScriptedLLM([
        _turn("CHAT", "I'll look up the selected deal again before preparing the update."),
        LLMTurn(content=None, tool_calls=[tool_call("find_crm_records", {"provider": "HUBSPOT", "object_type": "deals", "query": "acme"})]),
        _crm_turn(properties={"amount": 1250}),
    ])

    body = _ok(service, _with_requester("The Acme one"))

    assert body["result"]["type"] == "CRM_RECORD_UPDATE_PROPOSAL"
    nudge = service.llm.calls[1]["messages"][-1]
    assert nudge["role"] == "tool" and "only promises to look something up" in nudge["content"]


def test_promise_guard_runs_only_once(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Let me check that."), _turn("CHAT", "Let me check that.")])

    body = _ok(service, _with_requester("Anything new?"))

    assert body["reply"]["content"] == "Let me check that."
    assert len(service.llm.calls) == 2
