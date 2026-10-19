"""Executive Briefing handoff: POST /api/v1/ai/briefings/generate.

Grouped like the handoff's §11 acceptance tests: route/auth, contract, data
integrity, idempotency/reliability.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.deps import get_briefing_store, get_llm_client
from app.main import app
from src.briefing_contract import SECTIONS, FactIndex, validate_response
from src.briefing_idempotency import BriefingIdempotencyStore
from src.config import settings
from src.llm import LLMRateLimitError, LLMTurn

from .fakes import ScriptedLLM, tool_call

SECRET = {"x-ai-actions-secret": "gateway-secret"}
URL = "/api/v1/ai/briefings/generate"
GROUPS = (
    "tasks", "meetings", "actionProposals", "sourceAnalyses", "agentActivity", "sales", "customers", "support",
    "finance", "vendors", "marketing", "productDesign", "roi", "aiQuality", "strategicNotes",
)


def _fact(id: str, source_type: str, data: dict, source_id: str | None = None) -> dict:
    return {"id": id, "sourceType": source_type, "sourceId": source_id or f"{id}-record", "capturedAt": "2026-10-16T04:00:00.000Z", "data": data}


def _facts() -> dict:
    facts = {group: {"availability": "UNAVAILABLE", "items": []} for group in GROUPS}
    facts["tasks"] = {"availability": "AVAILABLE", "items": [
        _fact("task-fact-1", "TASK", {"title": "Review enterprise renewal", "status": "TO_DO", "priority": "HIGH"}),
        _fact("task-fact-2", "TASK", {"title": "Ship onboarding flow", "status": "DONE", "priority": "LOW"}),
        _fact("task-fact-3", "TASK", {"title": "Migrate billing provider", "status": "BLOCKED", "priority": "MEDIUM"}),
    ]}
    facts["meetings"] = {"availability": "AVAILABLE", "items": [
        _fact("meeting-fact-1", "MEETING", {"title": "Weekly pipeline sync", "startsAt": "2026-10-16T08:00:00.000Z"}),
    ]}
    facts["actionProposals"] = {"availability": "AVAILABLE", "items": [
        _fact("proposal-fact-pending", "ACTION_PROPOSAL", {"proposalId": "req-1:task-001", "status": "PENDING", "title": "Send the renewal quote"}),
        _fact("proposal-fact-failed", "ACTION_PROPOSAL", {"proposalId": "req-1:meeting-002", "status": "FAILED", "title": "Schedule renewal call"}),
        _fact("proposal-fact-clarify", "ACTION_PROPOSAL", {"proposalId": "req-2:task-001", "status": "NEEDS_CLARIFICATION", "title": "Book design review"}),
        _fact("proposal-fact-executed", "ACTION_PROPOSAL", {"proposalId": "req-3:task-001", "status": "EXECUTED", "title": "Create kickoff task"}),
    ]}
    facts["sourceAnalyses"] = {"availability": "PARTIAL", "items": [
        _fact("analysis-fact-1", "SOURCE_ANALYSIS", {"summary": "Customer raised a pricing objection", "sentiment": "NEGATIVE"}),
    ]}
    facts["agentActivity"] = {"availability": "AVAILABLE", "items": []}
    facts["customers"] = {"availability": "PARTIAL", "items": [
        _fact("customer-fact-1", "CUSTOMER", {"name": "Acme", "healthScore": 42, "riskLevel": "HIGH"}),
    ]}
    facts["finance"] = {"availability": "AVAILABLE", "items": [
        _fact("finance-fact-revenue", "INVOICE_SUMMARY", {"label": "Invoiced revenue", "value": 12000, "unit": "USD"}),
        _fact("finance-fact-platform", "PLATFORM_SUBSCRIPTION", {"label": "Noltra subscription", "value": 499, "unit": "USD"}),
    ]}
    return facts


def _request(briefing_type: str = "TODAY", **overrides) -> dict:
    body = {
        "schemaVersion": "1.0",
        "jobId": f"briefing-org-scope-{briefing_type.lower()}-2026-10-16-input",
        "idempotencyKey": f"briefing-org-scope-{briefing_type.lower()}-2026-10-16-input-fullhash",
        "organizationId": "6ab750484438958c8b717d1e",
        "briefingType": briefing_type,
        "period": {"start": "2026-10-15T18:00:00.000Z", "end": "2026-10-16T18:00:00.000Z", "timezone": "Asia/Dhaka"},
        "requester": {"userId": "6ab750494438958c8b717d20", "name": "Example Owner", "language": "en", "scopeHash": "scope-hash-1"},
        "organization": {"name": "Example Organization", "industry": "Software"},
        "agents": [
            {"id": "agent-laura", "name": "Laura", "type": "CHIEF_OF_STAFF", "status": "ACTIVE"},
            {"id": "agent-stitch", "name": "Stitchwork", "type": "OPERATIONS", "status": "ACTIVE"},
        ],
        "agentPolicy": {
            "defaults": {"enabled": True, "approvalRequired": True, "concurrencyLimit": None},
            "overrides": [{"agentId": "agent-stitch", "enabled": False, "approvalRequired": True, "concurrencyLimit": None}],
        },
        "facts": _facts(),
        "generatedAt": "2026-10-16T06:00:00.000Z",
    }
    body.update(overrides)
    return body


def _draft(**overrides) -> LLMTurn:
    args = {
        "summary": "One high-priority renewal needs review and two proposals await a decision.",
        "trajectory": "NEUTRAL",
        "confidence": 0.95,
        "headline_metrics": [],
        "sections": [],
        **overrides,
    }
    return LLMTurn(content=None, tool_calls=[tool_call("submit_executive_briefing", args)])


class SlowLLM:
    """Counts calls and takes `delay` seconds to answer with `turn`."""

    def __init__(self, turn: LLMTurn | None = None, delay: float = 0.3, error: Exception | None = None) -> None:
        self.turn, self.delay, self.error, self.calls = turn or _draft(), delay, error, 0

    async def complete(self, **_kwargs) -> LLMTurn:
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.turn


class Service:
    def __init__(self, tmp_path) -> None:
        self.store = BriefingIdempotencyStore(tmp_path / "briefings.sqlite3")
        self.llm: object | None = None
        self.client = TestClient(app)
        app.dependency_overrides[get_briefing_store] = lambda: self.store
        app.dependency_overrides[get_llm_client] = lambda: self.llm

    def post(self, body: dict, headers: dict | None = None):
        return self.client.post(URL, headers=SECRET if headers is None else headers, json=body)


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    yield Service(tmp_path)
    app.dependency_overrides.clear()


def _section(body: dict, section_id: str) -> dict:
    return next(s for s in body["sections"] if s["id"] == section_id)


def _assert_valid(body: dict, request: dict) -> None:
    assert validate_response(body, request, FactIndex(request["facts"])) == []


# ---------------------------------------------------------------------------
# Route and authentication
# ---------------------------------------------------------------------------


def test_canonical_route_is_published_in_openapi(service):
    assert URL in service.client.get("/openapi.json").json()["paths"]


def test_legacy_briefing_route_is_removed(service):
    assert "/api/v1/ai/chief-of-staff/briefings" not in service.client.get("/openapi.json").json()["paths"]


@pytest.mark.parametrize("headers", [{}, {"x-ai-actions-secret": "wrong"}])
def test_missing_or_incorrect_secret_is_401(service, headers):
    response = service.post(_request(), headers=headers)
    assert response.status_code == 401
    assert "detail" in response.json()


def test_response_is_raw_and_never_calls_back(service, monkeypatch):
    async def no_network(*_args, **_kwargs):
        raise AssertionError("the AI Backend must not call the Main Backend")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    response = service.post(_request())
    assert response.status_code == 200
    body = response.json()
    assert not {"success", "data", "backend_result", "briefing_id"} & set(body)
    assert set(body) == {"jobId", "briefingType", "period", "summary", "trajectory", "headlineMetrics", "sections", "sourceRefs", "confidence"}


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("briefing_type", ["TODAY", "TEAM_CHALLENGES", "WEEKLY_REVIEW"])
def test_every_type_accepts_the_common_envelope(service, briefing_type):
    request = _request(briefing_type)
    response = service.post(request)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["jobId"] == request["jobId"]
    assert body["briefingType"] == briefing_type
    assert body["period"] == request["period"]
    assert [s["id"] for s in body["sections"]] == [d.id for d in SECTIONS[briefing_type]]
    assert len(body["sections"]) == {"TODAY": 11, "TEAM_CHALLENGES": 12, "WEEKLY_REVIEW": 12}[briefing_type]
    for section in body["sections"]:
        if section["availability"] == "UNAVAILABLE":
            assert section["items"] == []
    _assert_valid(body, request)


def test_registry_matches_supplied_facts_exactly(service):
    request = _request()
    body = service.post(request).json()
    supplied = {f["id"]: f for g in request["facts"].values() for f in g["items"]}
    cited = {r for m in body["headlineMetrics"] for r in m["sourceRefs"]} | {r for s in body["sections"] for i in s["items"] for r in i["sourceRefs"]}
    registry = {r["ref"]: r for r in body["sourceRefs"]}
    assert cited == set(registry)
    for ref, entry in registry.items():
        fact = supplied[ref]
        assert (entry["sourceType"], entry["sourceId"], entry["capturedAt"]) == (fact["sourceType"], fact["sourceId"], fact["capturedAt"])


def test_proposal_decisions_follow_proposal_status(service):
    body = service.post(_request()).json()
    items = {i["sourceRefs"][0]: i for i in _section(body, "ceo_action_items")["items"]}
    assert (items["proposal-fact-pending"]["recommendationOnly"], items["proposal-fact-pending"]["proposalId"], items["proposal-fact-pending"]["proposalAction"]) == (False, "req-1:task-001", "APPROVE")
    assert (items["proposal-fact-failed"]["recommendationOnly"], items["proposal-fact-failed"]["proposalAction"]) == (False, "RETRY")
    assert items["proposal-fact-clarify"]["recommendationOnly"] is True
    assert items["proposal-fact-clarify"]["proposalId"] == "req-2:task-001"
    assert "proposalAction" not in items["proposal-fact-clarify"]
    assert "proposal-fact-executed" not in items
    executable = [i for s in body["sections"] for i in s["items"] if not i["recommendationOnly"]]
    assert {i["proposalAction"] for i in executable} <= {"APPROVE", "RETRY"}
    assert all(i["proposalId"] in ("req-1:task-001", "req-1:meeting-002") for i in executable)


def test_model_draft_is_sanitized_against_the_fact_index(service):
    service.llm = ScriptedLLM([_draft(sections=[
        {"id": "primary_focus", "summary": "Focus on the renewal.", "items": [
            {"label": "Review enterprise renewal", "severity": "HIGH", "source_refs": ["task-fact-1"], "status": "Email sent"},
            {"label": "Invented customer escalation", "severity": "CRITICAL", "source_refs": ["made-up-fact"]},
        ]},
        {"id": "ceo_action_items", "summary": "Two decisions.", "items": [
            {"label": "Approve the renewal quote", "severity": "MEDIUM", "source_refs": [], "proposal_id": "req-1:task-001"},
            {"label": "Retry the call", "severity": "HIGH", "source_refs": ["proposal-fact-failed"], "proposal_id": "req-1:meeting-002"},
            {"label": "Re-run kickoff", "severity": "LOW", "source_refs": ["proposal-fact-executed"], "proposal_id": "req-3:task-001"},
            {"label": "Approve an unknown proposal", "severity": "LOW", "source_refs": ["task-fact-1"], "proposal_id": "fake-proposal"},
        ]},
        {"id": "financial_pulse", "summary": "Revenue as invoiced.", "items": [
            {"label": "Platform fee", "severity": "INFO", "source_refs": ["finance-fact-platform"], "value": 499, "unit": "CURRENCY_USD"},
            {"label": "Invoiced revenue", "severity": "INFO", "source_refs": ["finance-fact-revenue"], "value": 13000, "unit": "CURRENCY_USD"},
        ]},
        {"id": "vendor_accountability", "summary": "Vendors are on track.", "items": [
            {"label": "Vendor X delivered", "severity": "INFO", "source_refs": ["task-fact-1"]},
        ]},
    ])])
    request = _request()
    response = service.post(request)
    assert response.status_code == 200, response.text
    body = response.json()
    _assert_valid(body, request)

    focus = _section(body, "primary_focus")["items"]
    assert [i["label"] for i in focus] == ["Review enterprise renewal"]
    assert "status" not in focus[0]  # "Email sent" implies an external action ran

    decisions = {i["label"]: i for i in _section(body, "ceo_action_items")["items"]}
    assert decisions["Approve the renewal quote"]["proposalAction"] == "APPROVE"
    assert decisions["Approve the renewal quote"]["sourceRefs"] == ["proposal-fact-pending"]
    assert decisions["Retry the call"]["proposalAction"] == "RETRY"
    assert decisions["Re-run kickoff"]["recommendationOnly"] is True and "proposalId" not in decisions["Re-run kickoff"]
    assert "proposalId" not in decisions["Approve an unknown proposal"]

    finance = _section(body, "financial_pulse")["items"]
    assert [i["label"] for i in finance] == ["Invoiced revenue"]  # platform billing is not business revenue
    assert "value" not in finance[0] and "unit" not in finance[0]  # 13000 is not in the cited fact
    vendors = _section(body, "vendor_accountability")
    assert vendors["availability"] == "UNAVAILABLE" and vendors["items"] == []
    assert vendors["summary"] == "Vendor data was not supplied."
    assert body["confidence"] < 0.95  # capped by data coverage


def test_model_without_structured_output_falls_back_to_grounded_briefing(service):
    service.llm = ScriptedLLM([LLMTurn(content="Here is your briefing!")])
    request = _request()
    response = service.post(request)
    assert response.status_code == 200
    _assert_valid(response.json(), request)


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(briefingType="DAILY"),
    lambda b: b.update(schemaVersion="2.0"),
    lambda b: b["facts"].pop("finance"),
    lambda b: b["facts"]["meetings"]["items"].append(copy.deepcopy(b["facts"]["tasks"]["items"][0])),
    lambda b: b["period"].update(timezone="Mars/Olympus"),
    lambda b: b["period"].update(end="2026-10-15T17:00:00.000Z"),
    lambda b: b["requester"].pop("scopeHash"),
])
def test_invalid_request_is_400_without_echoing_facts(service, mutate):
    body = _request()
    mutate(body)
    response = service.post(body)
    assert response.status_code == 400
    assert "Review enterprise renewal" not in response.text


# ---------------------------------------------------------------------------
# Data integrity
# ---------------------------------------------------------------------------


def test_unavailable_domains_are_never_zero(service):
    body = service.post(_request()).json()
    for section_id in ("pipeline_revenue", "vendor_accountability", "marketing_growth", "design_status", "ceo_notes"):
        section = _section(body, section_id)
        assert section["availability"] == "UNAVAILABLE" and section["items"] == []
    assert not any(m["unit"] == "COUNT" and m["value"] == 0 for m in body["headlineMetrics"])
    assert not any(r.startswith("finance-fact-platform") for m in body["headlineMetrics"] for r in m["sourceRefs"])


def test_partial_data_is_flagged_and_excluded_from_headline_metrics(service):
    service.llm = ScriptedLLM([_draft(headline_metrics=[
        {"key": "at_risk_customers", "label": "At-risk customers", "value": 1, "unit": "COUNT", "direction": "UP", "severity": "HIGH", "source_refs": ["customer-fact-1"]},
        {"key": "revenue", "label": "Invoiced revenue", "value": 12000, "unit": "CURRENCY_USD", "direction": "UNKNOWN", "severity": "INFO", "source_refs": ["finance-fact-revenue"]},
        {"key": "platform", "label": "Platform revenue", "value": 499, "unit": "CURRENCY_USD", "direction": "UNKNOWN", "severity": "INFO", "source_refs": ["finance-fact-platform"]},
        {"key": "invented", "label": "Pipeline value", "value": 250000, "unit": "CURRENCY_USD", "direction": "UP", "severity": "INFO", "source_refs": ["task-fact-1"]},
        {"key": "zero", "label": "Open tickets", "value": 0, "unit": "COUNT", "direction": "FLAT", "severity": "INFO", "source_refs": ["task-fact-1"]},
        {"key": "open_tasks", "label": "Open tasks", "value": 2, "unit": "COUNT", "direction": "UNKNOWN", "severity": "INFO", "source_refs": ["task-fact-1", "task-fact-3"]},
    ])])
    body = service.post(_request()).json()
    assert [m["key"] for m in body["headlineMetrics"]] == ["revenue", "open_tasks"]
    client_health = _section(body, "client_health")
    assert client_health["availability"] == "PARTIAL"


def test_partial_section_summary_says_it_is_not_organization_wide(service):
    body = service.post(_request()).json()
    assert "not an organization-wide view" in _section(body, "client_health")["summary"]


def test_disabled_agents_are_not_offered_to_the_model(service):
    service.llm = ScriptedLLM([_draft()])
    service.post(_request())
    prompt = service.llm.calls[0]["messages"][0]["content"]
    assert "Laura" in prompt and "Stitchwork" not in prompt
    assert "gateway-secret" not in prompt and "scope-hash-1" not in prompt


# ---------------------------------------------------------------------------
# Idempotency and reliability
# ---------------------------------------------------------------------------


def test_identical_replay_returns_the_same_response_without_regenerating(service):
    service.llm = ScriptedLLM([_draft()])  # a second model call would raise
    first = service.post(_request())
    retry = _request(generatedAt="2026-10-16T06:00:05.000Z")
    retry["facts"]["tasks"]["items"].reverse()  # same facts, different order
    second = service.post(retry)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


@pytest.mark.parametrize("mutate", [
    lambda b: b["facts"]["tasks"]["items"][0]["data"].update(status="DONE"),
    lambda b: b["facts"]["sales"].update(availability="PARTIAL"),
    lambda b: b["requester"].update(scopeHash="other-scope"),
    lambda b: b["requester"].update(userId="someone-else"),
    lambda b: b["period"].update(start="2026-10-15T17:00:00.000Z"),
])
def test_same_key_with_different_input_is_409(service, mutate):
    assert service.post(_request()).status_code == 200
    changed = _request()
    mutate(changed)
    response = service.post(changed)
    assert response.status_code == 409
    assert "detail" in response.json()


async def test_concurrent_duplicates_generate_once_and_agree(service):
    service.llm = SlowLLM(delay=0.3)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(*(client.post(URL, headers=SECRET, json=_request()) for _ in range(3)))
    assert [r.status_code for r in responses] == [200, 200, 200]
    assert responses[0].json() == responses[1].json() == responses[2].json()
    assert service.llm.calls == 1


@pytest.mark.parametrize("error, status", [
    (LLMRateLimitError("OpenAI rate limit: secret details"), 429),
    (RuntimeError("OpenAI request failed: upstream 502"), 503),
])
def test_model_failures_are_bounded_retryable_errors(service, error, status):
    service.llm = SlowLLM(delay=0, error=error)
    response = service.post(_request())
    assert response.status_code == status
    assert "secret details" not in response.text and "upstream" not in response.text
    service.llm = ScriptedLLM([_draft()])  # the failed attempt released its claim
    assert service.post(_request()).status_code == 200


def test_model_timeout_is_408(service, monkeypatch):
    monkeypatch.setattr(settings, "briefing_llm_timeout_seconds", 0.05)
    service.llm = SlowLLM(delay=1)
    assert service.post(_request()).status_code == 408


def test_store_claims_conflicts_and_lease_takeover(tmp_path):
    store = BriefingIdempotencyStore(tmp_path / "s.sqlite3", lease_seconds=0.2)
    assert store.claim("k", "fp", "a").state == "CLAIMED"
    assert store.claim("k", "fp", "b").state == "BUSY"
    assert store.claim("k", "other", "b").state == "CONFLICT"
    time.sleep(0.25)
    assert store.claim("k", "fp", "b").state == "CLAIMED"  # crashed owner's lease expired
    assert store.complete("k", "b", {"v": 1}) == {"v": 1}
    assert store.complete("k", "a", {"v": 2}) == {"v": 1}  # first completion wins
    claim = BriefingIdempotencyStore(tmp_path / "s.sqlite3").claim("k", "fp", "c")  # durable across instances
    assert (claim.state, claim.response) == ("DONE", {"v": 1})


def test_store_is_safe_across_threads(tmp_path):
    store = BriefingIdempotencyStore(tmp_path / "t.sqlite3")
    results: list[str] = []
    threads = [threading.Thread(target=lambda n=n: results.append(store.claim("k", "fp", f"o{n}").state)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["BUSY"] * 7 + ["CLAIMED"]


# ---------------------------------------------------------------------------
# Final validator rejects contract violations
# ---------------------------------------------------------------------------


def _valid_body(service) -> tuple[dict, dict]:
    request = _request()
    return service.post(request).json(), request


@pytest.mark.parametrize("mutate, expected", [
    (lambda b: _section(b, "primary_focus")["items"][0]["sourceRefs"].append("unknown-fact"), "unknown"),
    (lambda b: _section(b, "vendor_accountability")["items"].append(copy.deepcopy(_section(b, "primary_focus")["items"][0])), "UNAVAILABLE but has items"),
    (lambda b: b["sections"].pop(3), "every required section"),
    (lambda b: b.update(jobId="other"), "jobId"),
    (lambda b: b["headlineMetrics"].append({**b["headlineMetrics"][0], "value": 0}), "zero COUNT"),
    (lambda b: next(i for i in _section(b, "ceo_action_items")["items"] if i.get("proposalAction") == "RETRY").update(proposalAction="APPROVE"), "not permitted"),
    (lambda b: _section(b, "primary_focus")["items"][0].update(value=3), "value and unit"),
])
def test_validator_rejects_violations(service, mutate, expected):
    body, request = _valid_body(service)
    mutate(body)
    problems = validate_response(body, request, FactIndex(request["facts"]))
    assert any(expected in p for p in problems), problems
