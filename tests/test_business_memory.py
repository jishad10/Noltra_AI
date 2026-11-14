"""Long-term business memory in chat turns: recall of owner-approved memories,
the recall lookup, and proposing new memories for the owner to review."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.deps import get_backend_context_client
from app.main import app
from src.backend_context import BackendContextError
from src.business_memory import parse_memories, proposed_memories, recall_query
from src.chat_lookups import LookupScope, LookupSession
from src.config import settings
from src.llm import LLMTurn

from .fakes import ScriptedLLM, tool_call
from .test_ai_chat import Service, _ok, _request, _turn
from .test_chat_lookups import REQUESTER, FakeContext

KONGKON = "6af40fef9ff07abe4d79f244"
GOAL = {"id": "m1", "kind": "GOAL", "content": "Reach $1M ARR by the end of Q4 2026.", "contactIds": [], "userIds": []}
PREFERENCE = {"id": "m2", "kind": "PREFERENCE", "content": "Kongkon prefers proposals by email before any call.",
              "contactIds": [KONGKON], "userIds": []}
PROMISE = {"id": "m3", "kind": "COMMITMENT", "content": "Send Kongkon the revised pricing.", "dueOn": "2026-11-20",
           "contactIds": [KONGKON], "userIds": []}


class MemoryContext(FakeContext):
    def __init__(self, memories=None, recall_fails=False, **kwargs) -> None:
        super().__init__(**kwargs)
        self.memories = memories or []
        self.recall_fails = recall_fails

    async def recall_business_memory(self, org, requester, *, contact_ids=None, search=None, limit=20):
        self.calls.append(("memory", org, requester, tuple(contact_ids or []), search, limit))
        if self.recall_fails:
            raise BackendContextError(503, "down")
        return {"organizationId": org, "items": self.memories}


@pytest.fixture
def service(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ai_actions_shared_secret", "gateway-secret")
    svc = Service(tmp_path)
    svc.context = MemoryContext(memories=[GOAL, PREFERENCE, PROMISE])
    app.dependency_overrides[get_backend_context_client] = lambda: svc.context
    yield svc
    app.dependency_overrides.clear()


def _with_requester(content: str, **overrides) -> dict:
    return _request(content, requester=dict(REQUESTER), **overrides)


def _kongkon_task_draft() -> dict:
    return {"id": "chat-draft-task-1", "kind": "TASK", "status": "NEEDS_CLARIFICATION", "revision": 1,
            "payload": {"title": "Prepare proposal for Kongkon", "customerId": KONGKON,
                        "description": "Customer: kongkon (kongkon@gmail.com)"},
            "questions": [{"id": "task-due-date--on-2026-11-20", "field": "dueDate", "question": "What time on November 20, 2026 is the task due?"}]}


# ---------------------------------------------------------------------------
# Recall
# ---------------------------------------------------------------------------


def test_owner_approved_memories_are_given_to_the_model(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Your goal is $1M ARR by the end of Q4.")])

    _ok(service, _with_requester("What is our revenue goal?", pendingDrafts=[_kongkon_task_draft()]))

    [call] = [c for c in service.context.calls if c[0] == "memory"]
    assert call[1:4] == ("6ab750484438958c8b717d1e", REQUESTER["userId"], (KONGKON,))  # scoped to the turn's customer
    assert call[4] == "What is our revenue goal?"
    system = service.llm.calls[0]["system"]
    assert "Business memory (owner-approved):\n- [GOAL] Reach $1M ARR by the end of Q4 2026." in system
    assert "- [COMMITMENT, due 2026-11-20] Send Kongkon the revised pricing." in system
    assert "never claim to keep anything" in system


def test_a_failed_recall_never_fails_the_turn(service):
    service.context = MemoryContext(recall_fails=True)
    service.llm = ScriptedLLM([_turn("CHAT", "Good morning!")])

    body = _ok(service, _with_requester("Good morning"))

    assert body["result"] == {"type": "MESSAGE"}
    assert "Business memory (owner-approved):\nnone" in service.llm.calls[0]["system"]


def test_without_main_backend_there_is_no_memory(service):
    app.dependency_overrides[get_backend_context_client] = lambda: None
    service.llm = ScriptedLLM([_turn("CHAT", "Hello.", remember=[{"kind": "GOAL", "content": "Grow 20%."}])])

    body = _ok(service, _with_requester("Good morning"))

    assert "memories" not in body
    assert "remember" not in json.dumps(service.llm.calls[0]["tools"])
    assert "Business memory" not in service.llm.calls[0]["system"]


def test_the_recall_lookup_searches_memory():
    context = MemoryContext(memories=[PROMISE])
    scope = LookupScope.from_request(_with_requester("What did I promise Kongkon?"), context)
    session = LookupSession(scope)

    result = json.loads(asyncio.run(session.execute("recall_business_memory", {"query": "Kongkon promise"})))

    assert result == {"memories": [{"kind": "COMMITMENT", "content": "Send Kongkon the revised pricing.", "dueOn": "2026-11-20"}]}
    assert context.calls[-1][4] == "Kongkon promise"
    assert "error" in json.loads(asyncio.run(session.execute("recall_business_memory", {"query": " "})))


def test_the_model_can_look_memory_up_before_answering(service):
    service.llm = ScriptedLLM([
        LLMTurn(content=None, tool_calls=[tool_call("recall_business_memory", {"query": "Kongkon"})]),
        _turn("CHAT", "You promised Kongkon the revised pricing by November 20."),
    ])

    body = _ok(service, _with_requester("What did I promise Kongkon?"))

    assert body["reply"]["content"] == "You promised Kongkon the revised pricing by November 20."
    tool_result = service.llm.calls[1]["messages"][-1]
    assert tool_result["role"] == "tool" and "revised pricing" in tool_result["content"]


# ---------------------------------------------------------------------------
# Proposing new memories
# ---------------------------------------------------------------------------


def test_stated_facts_are_proposed_as_memories_for_review(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Noted - that goal is clear.", remember=[
        {"kind": "FINANCIAL_TARGET", "content": "Keep  gross margin above 40% in 2027. "},
        {"kind": "COMMITMENT", "content": "Send Kongkon the signed contract.", "customer": "Kongkon", "due_local_date": "2026-11-25"},
        {"kind": "GOSSIP", "content": "not a kind"},
        {"kind": "GOAL", "content": "Reach $1M ARR by the end of Q4 2026."},  # already approved: not proposed again
    ])])

    body = _ok(service, _with_requester("Our target is to keep gross margin above 40% in 2027, and I promised Kongkon the signed contract by the 25th.",
                                        pendingDrafts=[_kongkon_task_draft()]))

    assert body["memories"] == [
        {"kind": "FINANCIAL_TARGET", "content": "Keep gross margin above 40% in 2027."},
        {"kind": "COMMITMENT", "content": "Send Kongkon the signed contract.", "contactIds": [KONGKON], "dueOn": "2026-11-25"},
    ]


def test_memories_are_replayed_with_the_turn(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Understood.", remember=[{"kind": "DECISION", "content": "We stopped selling the Basic plan."}])])
    body = _with_requester("We decided to stop selling the Basic plan.")

    first, replay = _ok(service, body), _ok(service, body)

    assert first == replay and first["memories"] == [{"kind": "DECISION", "content": "We stopped selling the Basic plan."}]


def test_a_customer_is_linked_only_through_an_id_the_organizer_confirmed():
    class Candidate:
        def __init__(self, id, name, email=None):
            self.id, self.name, self.email = id, name, email

    confirmed = [Candidate(KONGKON, "kongkon", "kongkon@gmail.com"), Candidate("c1", "Amit Rahman", "amit@acme.com")]
    args = {"remember": [
        {"kind": "PREFERENCE", "content": "Kongkon prefers WhatsApp.", "customer": "kongkon@gmail.com"},
        {"kind": "PREFERENCE", "content": "Amit prefers calls.", "customer": "Amit Rahman"},       # "c1" is not a Main Backend id
        {"kind": "PREFERENCE", "content": "Rahim prefers email.", "customer": "Rahim"},          # never confirmed
        {"kind": "OPEN_ITEM", "content": "Fourth item is over the cap."},
    ]}

    memories = proposed_memories(args, [], confirmed, {})

    assert memories == [
        {"kind": "PREFERENCE", "content": "Kongkon prefers WhatsApp.", "contactIds": [KONGKON]},
        {"kind": "PREFERENCE", "content": "Amit prefers calls."},
        {"kind": "PREFERENCE", "content": "Rahim prefers email."},
    ]


def test_recall_query_and_parsing_are_bounded():
    request = _with_requester("x" * 500, pendingDrafts=[_kongkon_task_draft()])
    contact_ids, search = recall_query(request, {d["id"]: d for d in request["pendingDrafts"]})
    assert contact_ids == [KONGKON] and len(search) == 300

    assert parse_memories({"items": [GOAL, {"kind": "NOPE", "content": "x"}, {"kind": "GOAL", "content": " "}, "junk"]}) == [
        {"kind": "GOAL", "content": "Reach $1M ARR by the end of Q4 2026."}]
    assert parse_memories(None) == []


def test_a_team_member_given_a_responsibility_is_not_searched_as_a_customer(service):
    service.llm = ScriptedLLM([_turn("CHAT", "Understood.", customer_mentions=["Rafiq", "Kongkon"], remember=[
        {"kind": "RESPONSIBILITY", "content": "Rafiq is responsible for the Dhaka sales team."}])])

    _ok(service, _with_requester("Rafiq is responsible for the Dhaka sales team; Kongkon is our biggest client."))

    searched = [c[3] for c in service.context.calls if c[0] == "search"]
    assert "Rafiq" not in searched and "Kongkon" in searched
