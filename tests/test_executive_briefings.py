"""`POST /api/v1/ai/briefings/generate` (AI Chief of Staff contract §4-§11)."""

from __future__ import annotations

import asyncio
import copy

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.deps import get_briefing_store, get_llm_client
from app.main import app
from src.briefing_idempotency import FileBriefingStore, RedisBriefingStore
from src.config import settings
from src.executive_briefing import REQUIRED_SECTION_IDS, BriefingInputs, generate_briefing, validate_briefing
from src.llm import LLMTurn

from . import cos_fixtures as fx
from .fakes import ScriptedLLM

SECRET = {"x-ai-actions-secret": "gateway-secret"}
ROUTE = "/api/v1/ai/briefings/generate"

EXPECTED_IDS = {
    "TODAY": ["primary_focus", "overnight_movements", "ceo_action_items", "pipeline_revenue", "client_health", "operational_status", "financial_pulse", "vendor_accountability", "marketing_growth", "design_status", "ceo_notes"],
    "TEAM_CHALLENGES": ["completed_milestones", "ceo_action_items", "next_day_decisions", "key_risks", "strategic_blockers", "financial_movements", "operational_metrics", "vendor_performance", "priority_alignment", "team_accountability", "escalations", "ceo_notes"],
    "WEEKLY_REVIEW": ["executive_summary", "roi_efficiency", "sales_revenue", "client_health", "delivery_milestones", "marketing_growth", "product_creative", "ai_system_health", "financial_movements", "vendor_performance", "strategic_shift", "ceo_notes"],
}


class Service:
    def __init__(self, tmp_path, store=None) -> None:
        self.store = store or FileBriefingStore(tmp_path / "briefings.json")
        self.llm = ScriptedLLM([])
        self.client = TestClient(app)
        app.dependency_overrides[get_briefing_store] = lambda: self.store
        app.dependency_overrides[get_llm_client] = lambda: self.llm

    def generate(self, body: dict, *turns: LLMTurn, headers: dict | None = None):
        self.llm.script.extend(turns)
        return self.client.post(ROUTE, headers=SECRET if headers is None else headers, json=body)


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    monkeypatch.setattr(settings, "briefing_narrative_llm_enabled", False)
    yield Service(tmp_path)
    app.dependency_overrides.clear()


def _section(body: dict, section_id: str) -> dict:
    return next(s for s in body["sections"] if s["id"] == section_id)


def _all_items(body: dict) -> list[dict]:
    return [i for s in body["sections"] for i in s["items"]]


# ---------------------------------------------------------------------------
# Sections and grounding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("briefing_type", ["TODAY", "TEAM_CHALLENGES", "WEEKLY_REVIEW"])
def test_every_required_section_is_returned_in_order(service, briefing_type):
    """Checklist 7, and every item references supplied facts."""
    request = fx.briefing_request(briefing_type)
    response = service.generate(request)

    assert response.status_code == 200
    body = response.json()
    assert [s["id"] for s in body["sections"]] == EXPECTED_IDS[briefing_type] == list(REQUIRED_SECTION_IDS[briefing_type])
    assert body["jobId"] == request["jobId"] and body["briefingType"] == briefing_type
    assert body["period"] == request["period"]
    assert validate_briefing(body, BriefingInputs(request)) == []


def test_today_fixture_content(service):
    body = service.generate(fx.briefing_request("TODAY")).json()

    assert body["headlineMetrics"] == [
        {"key": "tasks_due_today", "label": "Tasks due today", "value": 1, "unit": "COUNT", "direction": "UNKNOWN", "severity": "MEDIUM", "sourceRefs": ["task-fact-1"]},
        {"key": "overdue_tasks", "label": "Overdue tasks", "value": 1, "unit": "COUNT", "direction": "UNKNOWN", "severity": "HIGH", "sourceRefs": ["task-fact-2"]},
        {"key": "meetings_today", "label": "Meetings today", "value": 1, "unit": "COUNT", "direction": "UNKNOWN", "severity": "INFO", "sourceRefs": ["meeting-fact-1"]},
        {"key": "pending_approvals", "label": "Proposals awaiting approval", "value": 1, "unit": "COUNT", "direction": "UNKNOWN", "severity": "MEDIUM", "sourceRefs": ["proposal-fact-1"]},
    ]
    focus = _section(body, "primary_focus")
    assert focus["availability"] == "AVAILABLE"
    assert {i["sourceRefs"][0] for i in focus["items"]} == {"task-fact-1", "task-fact-2", "task-fact-4", "meeting-fact-1"}
    review = next(i for i in focus["items"] if i["sourceRefs"] == ["task-fact-1"])
    assert review["detail"] == "Due 2026-09-18 17:00 (Asia/Dhaka)"  # 11:00Z in the supplied timezone
    assert _section(body, "operational_status")["availability"] == "UNAVAILABLE"
    refs = {r["ref"]: r for r in body["sourceRefs"]}
    assert refs["task-fact-1"] == {"ref": "task-fact-1", "sourceType": "TASK", "sourceId": "66dd9bdfa847ea856c7b4101", "capturedAt": "2026-09-18T05:30:00.000Z"}


def test_decision_cards_use_only_real_proposal_ids_from_facts(service):
    items = {i["status"]: i for i in _section(service.generate(fx.briefing_request("TODAY")).json(), "ceo_action_items")["items"]}

    assert items["PENDING"]["recommendationOnly"] is False
    assert items["PENDING"]["proposalId"] == fx.PENDING_PROPOSAL_ID and items["PENDING"]["proposalAction"] == "APPROVE"
    assert items["FAILED"]["proposalId"] == fx.FAILED_PROPOSAL_ID and items["FAILED"]["proposalAction"] == "RETRY"
    clarify = items["NEEDS_CLARIFICATION"]
    assert clarify["recommendationOnly"] is True and "proposalAction" not in clarify
    assert clarify["detail"] == "What email address should be used to invite Hassan?"
    assert "EXECUTED" not in items


def test_unavailable_domains_stay_unavailable_and_a_missing_category_is_not_422(service):
    """Checklist 8 (unavailable half): finance/CRM/vendor are unknown, not zero."""
    request = fx.briefing_request("TODAY")
    del request["facts"]["vendors"]  # an omitted category is UNAVAILABLE too
    body = service.generate(request).json()

    for section_id in ("financial_pulse", "vendor_accountability"):
        section = _section(body, section_id)
        assert section["availability"] == "UNAVAILABLE" and section["items"] == []
        assert section["summary"].startswith("Not supplied: ") and "This section is unavailable." in section["summary"]
    assert "Not supplied: Customers, Agent activity, Finance, Vendors." in body["summary"]
    assert not any(m["key"].startswith(("finance", "vendor", "customer")) for m in body["headlineMetrics"])


def test_partial_call_data_is_labeled_and_never_generalized(service):
    """Checklist 8 (partial half): one call's HIGH risk stays a single-source signal."""
    body = service.generate(fx.briefing_request("TODAY")).json()

    health = _section(body, "client_health")
    assert health["availability"] == "PARTIAL"
    (signal,) = health["items"]
    assert signal["label"] == "Source-level signal: Google Meet with Acme"
    assert signal["detail"] == "Risk HIGH in this single Google Meet only; not a customer-wide trend."
    assert "Partial data (Source analyses): covers only the supplied records, not the whole organization." in health["summary"]
    assert "Not supplied: Customers." in health["summary"]
    assert all("analysis-fact-1" not in m["sourceRefs"] for m in body["headlineMetrics"])
    marketing = _section(body, "marketing_growth")
    assert marketing["availability"] == "PARTIAL" and marketing["items"][0]["value"] == 38.5


def test_platform_subscription_is_never_customer_revenue(service):
    pipeline = _section(service.generate(fx.briefing_request("TODAY")).json(), "pipeline_revenue")

    (item,) = pipeline["items"]
    assert item["sourceRefs"] == ["sales-fact-1"]
    assert (item["value"], item["unit"]) == (48000, "CURRENCY_USD")


def test_available_with_no_items_is_a_known_zero(service):
    facts = copy.deepcopy(fx.ALL_FACTS)
    facts["tasks"] = {"availability": "AVAILABLE", "items": []}
    facts["meetings"] = {"availability": "AVAILABLE", "items": []}
    body = service.generate(fx.briefing_request("TODAY", facts=facts)).json()

    focus = _section(body, "primary_focus")
    assert focus["availability"] == "AVAILABLE" and focus["items"] == []
    assert focus["summary"] == "No overdue, due-today, or high-priority open tasks and no meetings today."
    assert [m["key"] for m in body["headlineMetrics"]] == ["pending_approvals"]


def test_agent_catalog_active_is_not_treated_as_runtime_health(service):
    body = service.generate(fx.briefing_request("WEEKLY_REVIEW")).json()

    section = _section(body, "ai_system_health")
    assert section["availability"] == "UNAVAILABLE" and section["items"] == []
    assert "not evidence of uptime, health, or workload" in section["summary"]


def test_team_challenges_and_weekly_content(service):
    team = service.generate(fx.briefing_request("TEAM_CHALLENGES")).json()
    assert [i["sourceRefs"] for i in _section(team, "completed_milestones")["items"]] == [["task-fact-3"]]
    assert {i["status"] for i in _section(team, "next_day_decisions")["items"]} == {"NEEDS_CLARIFICATION", "DUE_NEXT_DAY"}
    assert _section(team, "strategic_blockers")["items"][0]["detail"] == "Waiting for budget approval"
    progress = _section(team, "priority_alignment")["items"][0]
    assert (progress["value"], progress["unit"], progress["sourceRefs"]) == (0.0, "PERCENT", ["task-fact-1", "task-fact-4"])
    owners = {i["label"]: i["value"] for i in _section(team, "team_accountability")["items"]}
    assert owners == {"Nadia Rahman": 1}

    weekly = service.generate(fx.briefing_request("WEEKLY_REVIEW")).json()
    assert [m["key"] for m in weekly["headlineMetrics"]] == ["tasks_completed", "meetings_in_period", "proposals_executed", "pending_approvals"]
    assert _section(weekly, "strategic_shift")["items"][0]["sourceRefs"] == ["note-fact-1"]
    assert weekly["period"] == fx.WEEK_PERIOD


# ---------------------------------------------------------------------------
# Rejection of invented references (checklist 9)
# ---------------------------------------------------------------------------


def test_validator_rejects_invented_refs_and_invented_proposal_ids(service):
    request = fx.briefing_request("TODAY")
    body = service.generate(request).json()
    inp = BriefingInputs(request)

    tampered = copy.deepcopy(body)
    _section(tampered, "primary_focus")["items"][0]["sourceRefs"] = ["task-fact-999"]
    assert any("'task-fact-999' is not a supplied fact" in e for e in validate_briefing(tampered, inp))

    tampered = copy.deepcopy(body)
    card = next(i for i in _section(tampered, "ceo_action_items")["items"] if i["recommendationOnly"] is False)
    card["proposalId"] = "66ee9bdfa847ea856c7b4fff"
    assert any("is not a supplied Main Backend proposal" in e for e in validate_briefing(tampered, inp))

    tampered = copy.deepcopy(body)
    _section(tampered, "financial_pulse")["availability"] = "AVAILABLE"
    assert any("financial_pulse: availability AVAILABLE" in e for e in validate_briefing(tampered, inp))

    tampered = copy.deepcopy(body)
    _section(tampered, "pipeline_revenue")["items"][0]["sourceRefs"] = ["task-fact-1"]
    assert any("outside this section's fact categories" in e for e in validate_briefing(tampered, inp))


def test_model_output_with_invented_refs_numbers_or_claims_is_dropped(service, monkeypatch):
    monkeypatch.setattr(settings, "briefing_narrative_llm_enabled", True)
    turn = fx.today_narrative_turn()
    turn.tool_calls[0].arguments["sections"].append({"id": "design_status", "summary": "I approved the redesign and it saved 12 hours."})

    body = service.generate(fx.briefing_request("TODAY"), turn).json()

    assert body["summary"].startswith("Today centers on the Acme quotation due at 17:00 Dhaka time")
    focus = _section(body, "primary_focus")
    rec = next(i for i in focus["items"] if i["label"] == "Confirm the Acme pricing position before the weekly sync")
    assert rec["recommendationOnly"] is True and rec["sourceRefs"] == ["task-fact-1", "meeting-fact-1"] and rec["severity"] == "HIGH"
    assert _section(body, "financial_pulse")["items"] == []  # invented finance-fact dropped
    assert "Cash runway" not in str(body)
    assert "I approved" not in _section(body, "design_status")["summary"]  # claim + invented number refused
    health = _section(body, "client_health")["summary"]
    assert health.startswith("The only customer signal is one Acme meeting that flagged pricing concerns.")
    assert "Partial data (Source analyses): covers only the supplied records" in health  # caveat re-attached
    assert validate_briefing(body, BriefingInputs(fx.briefing_request("TODAY"))) == []


def test_invented_numbers_in_the_model_summary_fall_back_to_the_grounded_summary(service, monkeypatch):
    monkeypatch.setattr(settings, "briefing_narrative_llm_enabled", True)
    turn = fx.narrative_turn(summary="Revenue grew 23% this week.", trajectory="POSITIVE", trajectory_refs=["made-up"], sections=[])

    body = service.generate(fx.briefing_request("TODAY"), turn).json()

    assert body["summary"].startswith("Tasks due today: 1. Overdue tasks: 1.")
    assert body["trajectory"] == "UNKNOWN"


# ---------------------------------------------------------------------------
# Idempotency (checklist 10, 11)
# ---------------------------------------------------------------------------


def test_same_key_and_input_replays_and_a_new_generated_at_is_not_a_conflict(service, monkeypatch):
    monkeypatch.setattr(settings, "briefing_narrative_llm_enabled", True)
    request = fx.briefing_request("TODAY")
    first = service.generate(request, fx.today_narrative_turn())
    retry = dict(request, generatedAt="2026-09-18T06:05:00.000Z")
    second = service.generate(retry)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(service.llm.calls) == 1


def test_same_key_with_changed_facts_is_409(service):
    request = fx.briefing_request("TODAY")
    assert service.generate(request).status_code == 200

    changed = copy.deepcopy(request)
    changed["facts"]["tasks"]["items"][0]["data"]["priority"] = "LOW"
    response = service.generate(changed)

    assert response.status_code == 409
    assert "different canonical input" in response.json()["detail"]


def test_requester_scope_participates_in_idempotency(service):
    request = fx.briefing_request("TODAY")
    assert service.generate(request).status_code == 200

    other_scope = copy.deepcopy(request)
    other_scope["requester"]["scopeHash"] = "scope-member-sales-only"
    assert service.generate(other_scope).status_code == 409

    other_scope["idempotencyKey"] = f"{request['idempotencyKey']}-member"
    assert service.generate(other_scope).status_code == 200


def test_a_failed_generation_releases_its_claim(service, monkeypatch):
    monkeypatch.setattr(settings, "briefing_narrative_llm_enabled", True)
    request = fx.briefing_request("TODAY")

    failed = service.generate(request, LLMTurn(content="no tool call", tool_calls=[]))
    assert failed.status_code == 503

    retried = service.generate(request, fx.today_narrative_turn())
    assert retried.status_code == 200


def test_rate_limited_model_is_429(service, monkeypatch):
    monkeypatch.setattr(settings, "briefing_narrative_llm_enabled", True)

    class RateLimited:
        script: list = []

        async def complete(self, **kwargs):
            raise RuntimeError("OpenAI request failed: Error code: 429 - rate limit exceeded")

    service.llm = RateLimited()
    assert service.generate(fx.briefing_request("TODAY")).status_code == 429


def test_redis_store_shares_idempotency_across_replicas(tmp_path, monkeypatch):
    """Two app replicas (two store instances) backed by one Redis server."""
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    monkeypatch.setattr(settings, "briefing_narrative_llm_enabled", False)
    server = fakeredis.FakeServer()
    replica_a = RedisBriefingStore(client=fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    replica_b = RedisBriefingStore(client=fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    request = fx.briefing_request("TODAY")
    try:
        first = Service(tmp_path, store=replica_a).generate(request)
        second = Service(tmp_path, store=replica_b).generate(request)
        changed = copy.deepcopy(request)
        changed["period"]["timezone"] = "UTC"
        conflict = Service(tmp_path, store=replica_b).generate(changed)
    finally:
        app.dependency_overrides.clear()

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert conflict.status_code == 409


def test_redis_claim_is_exclusive_and_release_is_owner_only():
    async def scenario():
        server = fakeredis.FakeServer()
        a = RedisBriefingStore(client=fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
        b = RedisBriefingStore(client=fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
        assert await a.claim("org:key", "h1", "token-a") is True
        assert await b.claim("org:key", "h1", "token-b") is False
        await b.release("org:key", "token-b")  # not the owner: no effect
        assert (await a.get("org:key"))["state"] == "PENDING"
        await a.release("org:key", "token-a")
        assert await a.get("org:key") is None

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Errors and auth
# ---------------------------------------------------------------------------


def test_missing_or_invalid_secret_is_401(service):
    assert service.generate(fx.briefing_request(), headers={}).status_code == 401
    assert service.generate(fx.briefing_request(), headers={"x-ai-actions-secret": "wrong"}).status_code == 401


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["period"].update(end=r["period"]["start"]),
        lambda r: r["period"].update(timezone="Mars/Olympus"),
        lambda r: r["period"].update(start="2026-09-18T00:00:00"),
        lambda r: r.update(briefingType="MONTHLY"),
        lambda r: r.update(schemaVersion="2.0"),
        lambda r: r["requester"].pop("scopeHash"),
        lambda r: r["facts"].update(finance={"availability": "UNAVAILABLE", "items": [fx.ALL_FACTS["tasks"]["items"][0]]}),
        lambda r: r["facts"]["meetings"]["items"].append(dict(fx.ALL_FACTS["tasks"]["items"][0])),
        lambda r: r["facts"].update(crmDeals={"availability": "AVAILABLE", "items": []}),
        lambda r: r["facts"]["tasks"]["items"][0].update(capturedAt="yesterday"),
    ],
    ids=["empty-period", "bad-timezone", "naive-period", "bad-type", "bad-schema", "no-scope", "unavailable-with-items", "duplicate-fact-id", "unknown-category", "bad-captured-at"],
)
def test_invalid_input_is_400(service, mutate):
    request = fx.briefing_request("TODAY")
    mutate(request)

    response = service.generate(request)

    assert response.status_code == 400
    assert service.llm.calls == []


def test_direct_engine_call_matches_the_route(service):
    request = fx.briefing_request("WEEKLY_REVIEW")
    direct = asyncio.run(generate_briefing(request, None, use_llm=False))
    assert service.generate(request).json() == direct
