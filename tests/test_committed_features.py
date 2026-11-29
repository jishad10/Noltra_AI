"""Proposal-committed features: CRM updates and support tickets from calls,
proactive attention assessment, delegation to specialist agents, and the
knowledge base (extract -> chunk -> embed -> search)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.attention import assess_attention, validate_report
from src.chat_business import ATTENTION, SUPPORT_TICKETS, execute_business_lookup
from src.chat_lookups import LookupScope, lookup_tool_specs
from src.delegation import DELEGATE_TOOL, make_delegate
from src.knowledge import KnowledgeError, chunk_text, extract_text, ingest_document, search_knowledge
from src.llm import LLMTurn

from .fakes import ScriptedLLM, tool_call
from .test_ai_jobs import _analysis, _meet_job, service  # noqa: F401  (pytest fixture)

ACME = {"id": "66cc9bdfa847ea856c7b41c1", "name": "Acme Ltd", "email": "ops@acme.test", "leadStatus": "QUALIFIED"}
CUSTOMERS = {"customers": [ACME]}


# ---------------------------------------------------------------------------
# Call / meeting analysis: UPDATE_CONTACT and CREATE_SUPPORT_TICKET
# ---------------------------------------------------------------------------


def _actions(service, *actions, **context):  # noqa: F811
    service.script(_analysis(list(actions)))
    response = service.analyze(_meet_job(**context))
    assert response.status_code == 200, response.text
    return response.json()["actions"]


def test_a_crm_update_is_proposed_only_for_a_matched_customer(service):  # noqa: F811
    actions = _actions(
        service,
        {"action_type": "UPDATE_CONTACT", "agent_type": "SALES", "title": "Update Acme", "customer_id": ACME["id"],
         "lead_status": "PROPOSAL", "details": "Acme asked for a proposal for 20 seats by Friday.", "confidence": 0.9},
        {"action_type": "UPDATE_CONTACT", "agent_type": "SALES", "title": "Update someone", "customer_id": "66cc9bdfa847ea856c7b4999",
         "details": "An id the backend never matched.", "confidence": 0.9},
        **CUSTOMERS,
    )
    assert [a["actionType"] for a in actions] == ["UPDATE_CONTACT"]
    assert actions[0]["actionId"] == "crm-update-001"
    assert actions[0]["payload"] == {
        "customerId": ACME["id"],
        "leadStatus": "PROPOSAL",
        "note": "Acme asked for a proposal for 20 seats by Friday.",
    }
    prompt = service.llm.calls[0]["messages"][0]["content"]
    assert "KNOWN CUSTOMERS" in prompt and ACME["id"] in prompt


def test_no_crm_update_without_known_customers_and_no_change_when_status_is_unchanged(service):  # noqa: F811
    assert _actions(
        service,
        {"action_type": "UPDATE_CONTACT", "agent_type": "SALES", "title": "Update", "customer_id": ACME["id"], "lead_status": "PROPOSAL", "confidence": 0.9},
    ) == []
    actions = _actions(
        service,
        {"action_type": "UPDATE_CONTACT", "agent_type": "SALES", "title": "Update", "customer_id": ACME["id"], "lead_status": "QUALIFIED", "confidence": 0.9},
        **CUSTOMERS,
    )
    assert actions == []  # QUALIFIED is already the customer's status and there is no note


def test_a_support_ticket_is_proposed_from_a_reported_problem(service):  # noqa: F811
    actions = _actions(
        service,
        {"action_type": "CREATE_SUPPORT_TICKET", "agent_type": "SUPPORT", "title": "Invoice charged twice",
         "details": "Acme was charged twice for October and wants a refund.", "ticket_priority": "HIGH",
         "ticket_category": "Billing", "customer_id": ACME["id"], "confidence": 0.88},
        {"action_type": "CREATE_SUPPORT_TICKET", "agent_type": "SUPPORT", "title": "x", "details": "too short a subject", "confidence": 0.5},
        **CUSTOMERS,
    )
    assert len(actions) == 1
    assert actions[0]["actionType"] == "CREATE_SUPPORT_TICKET"
    assert actions[0]["actionId"] == "ticket-001"
    assert actions[0]["payload"] == {
        "subject": "Invoice charged twice",
        "description": "Acme was charged twice for October and wants a refund.",
        "category": "Billing",
        "priority": "HIGH",
        "customerId": ACME["id"],
    }


def test_tasks_from_a_call_are_linked_to_the_matched_customer(service):  # noqa: F811
    actions = _actions(
        service,
        {"action_type": "CREATE_TASK", "agent_type": "SALES", "title": "Send Acme the proposal", "customer_id": ACME["id"], "confidence": 0.9},
        {"action_type": "CREATE_TASK", "agent_type": "SALES", "title": "Send the deck", "customer_id": "not-an-id", "confidence": 0.9},
        **CUSTOMERS,
    )
    assert actions[0]["payload"]["customerId"] == ACME["id"]
    assert "customerId" not in actions[1]["payload"]


# ---------------------------------------------------------------------------
# Proactive attention
# ---------------------------------------------------------------------------

SIGNALS = [
    {"id": "TASK_OVERDUE:t1", "kind": "TASK_OVERDUE", "urgency": "IMPORTANT", "title": "Overdue task: Send quote", "detail": "Due 2 days ago.", "recommendedAction": "Reschedule it."},
    {"id": "DEAL_PAST_CLOSE:d1", "kind": "DEAL_PAST_CLOSE", "urgency": "URGENT", "title": "Deal past close: Acme", "detail": "USD 40,000.", "recommendedAction": "Call Acme."},
]


def test_attention_report_never_invents_or_drops_an_item():
    report = validate_report(
        {"summary": "Good morning Mordy.", "items": [
            {"signalId": "TASK_OVERDUE:t1", "urgency": "URGENT", "headline": "Send the Acme quote today", "why": "Two days late.", "recommendedAction": "Send it now."},
            {"signalId": "MADE_UP:x", "urgency": "URGENT", "headline": "Invented", "why": "", "recommendedAction": ""},
        ]},
        SIGNALS,
        "Mordy",
    )
    assert [i["signalId"] for i in report["items"]] == ["TASK_OVERDUE:t1", "DEAL_PAST_CLOSE:d1"]
    assert report["items"][0]["headline"] == "Send the Acme quote today"
    assert report["items"][1] == {"signalId": "DEAL_PAST_CLOSE:d1", "urgency": "URGENT", "headline": "Deal past close: Acme", "why": "USD 40,000.", "recommendedAction": "Call Acme."}


def test_attention_assessment_uses_the_model_and_falls_back_without_one():
    llm = ScriptedLLM([LLMTurn(content=None, tool_calls=[tool_call("submit_attention_report", {"summary": "Two things today.", "items": []})])])
    request = {"requester": {"name": "Mordy"}, "signals": SIGNALS, "now": "2026-11-30T08:00:00Z"}
    report = asyncio.run(assess_attention(request, llm))
    assert report["summary"] == "Two things today."
    assert len(report["items"]) == 2 and report["items"][0]["urgency"] == "URGENT"

    offline = asyncio.run(assess_attention(request, None))
    assert offline["summary"].startswith("Good morning, Mordy.")
    assert [i["urgency"] for i in offline["items"]] == ["URGENT", "IMPORTANT"]


def test_attention_endpoint_requires_the_service_secret(service):  # noqa: F811
    body = {"organizationId": "org-1", "requester": {"name": "Mordy"}, "signals": SIGNALS}
    assert service.client.post("/api/v1/ai/attention/assess", json=body).status_code == 401
    service.script(LLMTurn(content=None, tool_calls=[tool_call("submit_attention_report", {"summary": "Busy day.", "items": []})]))
    response = service.client.post("/api/v1/ai/attention/assess", headers={"x-ai-actions-secret": "gateway-secret"}, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["summary"] == "Busy day."
    assert {i["signalId"] for i in response.json()["items"]} == {"TASK_OVERDUE:t1", "DEAL_PAST_CLOSE:d1"}


class _Client:
    def __init__(self, bodies):
        self.bodies = bodies
        self.calls = []

    async def user_get(self, path, token, params=None):
        self.calls.append((path, params))
        return self.bodies[path]


def test_chat_lookups_read_attention_and_tickets_as_the_organizer():
    from datetime import datetime, timezone

    client = _Client({
        "/api/v1/chief-of-staff/attention": {"summary": "2 things.", "counts": {"URGENT": 1}, "items": [{"urgency": "URGENT", "kind": "DEAL_PAST_CLOSE", "headline": "Acme past close", "why": "x", "recommendedAction": "Call", "entityId": "secret-id"}]},
        "/api/v1/customer-support/tickets": {"items": [{"ticketNumber": "TCK-1", "subject": "Refund", "priority": "HIGH", "status": "OPEN", "createdAt": "2026-11-27T00:00:00Z", "customerId": "c1"}], "pagination": {"total": 1}},
    })
    scope = SimpleNamespace(access_token="token", client=client, now=datetime(2026, 11, 30, tzinfo=timezone.utc))
    attention = json.loads(asyncio.run(execute_business_lookup(scope, ATTENTION, {})))
    assert attention["items"] == [{"urgency": "URGENT", "kind": "DEAL_PAST_CLOSE", "headline": "Acme past close", "why": "x", "recommendedAction": "Call"}]
    tickets = json.loads(asyncio.run(execute_business_lookup(scope, SUPPORT_TICKETS, {"priority": "high"})))
    assert tickets["tickets"][0] == {"ticketNumber": "TCK-1", "subject": "Refund", "priority": "HIGH", "status": "OPEN", "openedDaysAgo": 3, "hasCustomer": True, "assigned": False}
    assert client.calls[1][1] == {"openOnly": "true", "priority": "HIGH", "limit": 20}


# ---------------------------------------------------------------------------
# Delegation to specialist agents
# ---------------------------------------------------------------------------


class _Runner:
    def __init__(self):
        self.calls = []

    async def run(self, agent_name, task, ctx, business_context="", on_event=None):
        self.calls.append((agent_name, task, ctx))
        return SimpleNamespace(summary="Two deals are stalled: Acme and Beta.", tool_calls=[SimpleNamespace(tool_name="crm.list_deals")])


def test_a_specialist_runs_read_only_as_the_organizer():
    runner = _Runner()
    delegate = make_delegate(runner, "org-1", "user-1", "token-1", "turn-1")
    result = json.loads(asyncio.run(delegate({"agent": "sales", "brief": "Which deals have stalled this month?"})))
    agent_name, brief, ctx = runner.calls[0]
    assert agent_name == "sales_agent" and brief == "Which deals have stalled this month?"
    assert ctx.read_only_only is True and ctx.access_token == "token-1" and ctx.organization_id == "org-1"
    assert result["findings"] == "Two deals are stalled: Acme and Beta." and result["toolsUsed"] == ["crm.list_deals"]
    assert "error" in json.loads(asyncio.run(delegate({"agent": "LEGAL", "brief": "x"})))


def test_delegation_is_offered_only_with_the_organizers_token():
    from datetime import datetime, timezone

    request = {"organizationId": "org-1", "requester": {"userId": "user-1"}, "context": {"effectiveTimezone": "UTC", "currentTime": datetime(2026, 11, 30, tzinfo=timezone.utc).isoformat()}}
    client = SimpleNamespace(configured=True)
    with_token = LookupScope.from_request(request, client, access_token="t", delegate=lambda args: None)
    without = LookupScope.from_request(request, client, access_token=None, delegate=lambda args: None)
    names = lambda scope: {s["function"]["name"] for s in lookup_tool_specs(scope)}  # noqa: E731
    assert DELEGATE_TOOL in names(with_token)
    assert DELEGATE_TOOL not in names(without)


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------


def test_chunks_are_bounded_and_overlap():
    paragraphs = "\n\n".join(f"Paragraph {i}. " + "word " * 60 for i in range(20))
    chunks = chunk_text(paragraphs, size=500, overlap=100)
    assert len(chunks) > 3
    assert all(len(c) <= 500 for c in chunks)
    assert chunks[1].split()[0] in chunks[0]  # the next chunk starts inside the previous one's tail


def test_extraction_reads_text_and_rejects_unknown_files():
    assert extract_text("prices.txt", "Pro plan: $49".encode()) == "Pro plan: $49"
    with pytest.raises(KnowledgeError):
        extract_text("photo.png", b"\x89PNG\r\n")
    with pytest.raises(KnowledgeError):
        extract_text("empty.txt", b"")


class _Embedder:
    model = "test-embed"
    dimensions = 3

    async def embed(self, texts):
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]


def test_ingest_returns_one_vector_per_chunk():
    result = asyncio.run(ingest_document("policy.md", ("Refunds within 30 days.\n\n" * 3).encode(), _Embedder()))
    assert result["embeddingModel"] == "test-embed" and result["dimensions"] == 3
    assert result["chunks"] and all(len(c["embedding"]) == 3 for c in result["chunks"])


def test_knowledge_search_returns_named_passages():
    class Client:
        async def search_knowledge(self, organization_id, requester_user_id, embedding, model, limit):
            assert (organization_id, requester_user_id, model, limit) == ("org-1", "user-1", "test-embed", 3)
            return {"items": [{"documentTitle": "Refund policy", "text": "Refunds within 30 days.", "score": 0.91}]}

    scope = SimpleNamespace(client=Client(), organization_id="org-1", requester_user_id="user-1")
    result = asyncio.run(search_knowledge(scope, _Embedder(), {"query": "refund window?", "limit": 3}))
    assert result["passages"] == [{"document": "Refund policy", "passage": "Refunds within 30 days.", "score": 0.91}]


# ---------------------------------------------------------------------------
# Cross-validation fixes
# ---------------------------------------------------------------------------


def test_legacy_text_files_are_not_decoded_as_utf16():
    assert extract_text("menu.txt", "Price list: café 10, crème 12.".encode("cp1252")) == "Price list: café 10, crème 12."
    assert extract_text("bom.txt", "﻿hello".encode("utf-16")) == "﻿hello" or extract_text("bom.txt", "hello".encode("utf-16")) == "hello"
    with pytest.raises(KnowledgeError):
        extract_text("report", b"no extension")
    with pytest.raises(KnowledgeError):
        extract_text("data.txt", b"bin\x00ary")


def test_corrupt_office_files_are_a_clean_422():
    for name, data in (("a.docx", b"PK\x03\x04garbage"), ("b.pdf", b"%PDF-1.4 broken")):
        with pytest.raises(KnowledgeError) as error:
            extract_text(name, data)
        assert error.value.status == 422


def test_long_paragraphs_keep_their_overlap():
    paragraph = " ".join(f"Sentence number {i} is here." for i in range(400))
    chunks = chunk_text(paragraph, size=1_200, overlap=200)
    overlapping = sum(1 for a, b in zip(chunks, chunks[1:]) if b.split()[0] in a.split()[-40:])
    assert overlapping >= len(chunks) - 2
    assert all(len(c) <= 1_200 for c in chunks)


def test_a_specialist_never_outlives_the_turn():
    import time

    runner = _Runner()
    delegate = make_delegate(runner, "org-1", "user-1", "token-1", "turn-1")

    async def scenario():
        delegate.deadline = asyncio.get_running_loop().time() + 3  # less than the reserve + minimum
        return json.loads(await delegate({"agent": "SALES", "brief": "Stalled deals?"}))

    assert "no time left" in asyncio.run(scenario())["error"]
    assert runner.calls == []
    delegate.deadline = None
    for _ in range(2):
        asyncio.run(delegate({"agent": "SALES", "brief": "x"}))
    assert "At most 2" in json.loads(asyncio.run(delegate({"agent": "SALES", "brief": "x"})))["error"]


def test_attention_survives_odd_model_output_and_duplicate_signals():
    report = validate_report({"items": [{"signalId": ["TASK_OVERDUE:t1"]}]}, SIGNALS, None)
    assert len(report["items"]) == 2
    deduped = asyncio.run(assess_attention({"signals": [SIGNALS[0], SIGNALS[0], {**SIGNALS[1], "urgency": "low"}]}, None))
    assert [i["signalId"] for i in deduped["items"]] == ["TASK_OVERDUE:t1", "DEAL_PAST_CLOSE:d1"]
    assert deduped["items"][1]["urgency"] == "IMPORTANT"  # unknown urgency falls back


def test_a_continued_draft_keeps_its_confirmed_customer():
    from src.chat_turn import _task

    draft = {"payload": {"title": "Old", "customerId": "6af40fef9ff07abe4d79f244"}}
    payload, _ = _task({"context": {"effectiveTimezone": "UTC", "currentTime": "2026-11-30T08:00:00+00:00"}, "message": {"content": "x"}}, draft, {"title": "New title"})
    # CHAT_EMIT_CUSTOMER_ID=false strips it when the turn is assembled (chat_turn: payload.pop).
    assert payload == {"title": "New title", "customerId": "6af40fef9ff07abe4d79f244"}


def test_malformed_customers_context_is_ignored(service):  # noqa: F811
    service.script(_analysis([]))
    assert service.analyze(_meet_job(customers=5)).status_code == 200
