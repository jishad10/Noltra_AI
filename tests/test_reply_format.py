"""`reply.content` as a safe HTML fragment, while the rest of the response and
the streamed preview are unchanged."""

from __future__ import annotations

import pytest

from src.config import settings
from src.reply_format import to_html, to_text

from .conftest import sse_events
from .fakes import ScriptedLLM, StreamingScriptedLLM
from .test_ai_chat import _meeting_draft, _ok, _request, _turn
from .test_ai_chat import service  # noqa: F401 - fixture

REPLY = "To prepare the meeting proposal, I need a few details:\n- What time should it start?\n- Zoom or Google Meet?"
HTML = "<p>To prepare the meeting proposal, I need a few details:</p><ul><li>What time should it start?</li><li>Zoom or Google Meet?</li></ul>"


@pytest.fixture
def html_replies(monkeypatch):
    monkeypatch.setattr(settings, "chat_reply_format", "html")


def test_text_becomes_paragraphs_lists_and_bold():
    assert to_html(REPLY) == HTML
    assert to_html("Steps:\n1. Draft it\n2) Send it\n\nI found **4** customers.\nNext line") == (
        "<p>Steps:</p><ol><li>Draft it</li><li>Send it</li></ol><p>I found <strong>4</strong> customers.<br>Next line</p>"
    )
    assert to_html("## Summary\nAll good") == "<p><strong>Summary</strong><br>All good</p>"


def test_nothing_can_inject_markup():
    rendered = to_html('Customer "<img src=x onerror=alert(1)>" & <script>alert(1)</script>')
    assert "<img" not in rendered and "<script" not in rendered
    assert rendered == "<p>Customer &quot;&lt;img src=x onerror=alert(1)&gt;&quot; &amp; &lt;script&gt;alert(1)&lt;/script&gt;</p>"


@pytest.mark.parametrize("text", [REPLY, "One line.", "A\n\nB\n- x\n- y\n\n1. one\n2. two", "Tom & Jerry's <deal> worth $5"])
def test_html_reads_back_as_the_same_text(text):
    import re

    words = lambda value: re.sub(r"(^|\s)(-|\d+\.)\s", " ", value).split()  # noqa: E731 - list markers aside
    assert words(to_text(to_html(text))) == words(text)


def test_plain_text_is_left_alone():
    assert to_text("I'll check <that> tomorrow") == "I'll check <that> tomorrow"


def test_json_reply_is_html_and_everything_else_is_unchanged(service, html_replies):  # noqa: F811
    service.llm = ScriptedLLM([_turn("CHAT", REPLY)])

    body = _ok(service, _request("hello"))

    assert body["reply"]["content"] == HTML
    assert body["result"] == {"type": "MESSAGE"}
    assert set(body) == {"schemaVersion", "turnId", "conversationId", "inReplyToMessageId", "reply", "result"}


def test_sse_streams_text_and_the_result_carries_html(service, html_replies):  # noqa: F811
    service.llm = StreamingScriptedLLM([_turn("CHAT", REPLY)])

    response = service.client.post("/api/v1/ai/chat", headers={"x-ai-actions-secret": "gateway-secret", "accept": "text/event-stream"}, json=_request("hello"))
    events = sse_events(response.text)

    shown = "".join(d["text"] for n, d in events if n == "text_delta")
    assert shown == REPLY and "text_reset" not in [n for n, _ in events]  # the live preview is plain text
    assert events[-1][0] == "result" and events[-1][1]["reply"]["content"] == HTML
    replay = sse_events(service.client.post("/api/v1/ai/chat", headers={"x-ai-actions-secret": "gateway-secret", "accept": "text/event-stream"}, json=_request("hello")).text)
    assert replay[-1][1]["reply"]["content"] == HTML


def test_earlier_html_replies_reach_the_model_as_text(service):  # noqa: F811
    service.llm = ScriptedLLM([_turn("CHAT", "Sure.")])
    body = _request("and the second one?")
    body["recentMessages"].insert(-1, {"id": "6acc73e5c89621797405eb99", "senderType": "AI", "content": HTML, "createdAt": "2026-10-17T06:09:00.000Z"})

    _ok(service, body)

    assistant = [m["content"] for m in service.llm.calls[0]["messages"] if m["role"] == "assistant"]
    assert "To prepare the meeting proposal, I need a few details:\n\n- What time should it start?\n- Zoom or Google Meet?" in assistant
    assert not any("<li>" in text for text in assistant)


def test_bullet_summary_never_returns_a_paragraph():
    from src.reply_format import bullet_summary

    assert bullet_summary(["  Pricing agreed  ", "1) Next call Friday", "• Send the deck", "", 5]) == (
        "- Pricing agreed\n- Next call Friday\n- Send the deck"
    )
    assert bullet_summary("Mr. Rahman joined. Dr. Sen asked about e.g. pricing. Deal size is 40k.") == (
        "- Mr. Rahman joined.\n- Dr. Sen asked about e.g. pricing.\n- Deal size is 40k."
    )
    assert bullet_summary("- already\n- bulleted") == "- already\n- bulleted"
    assert bullet_summary(None) == "" and bullet_summary([]) == ""
    assert bullet_summary([f"Point {i}." for i in range(30)]).count("\n") == 14  # at most 15 points
