"""Reading the reply out of a tool call's arguments while they are still arriving."""

from __future__ import annotations

import json

import pytest

from src.partial_json import partial_string_field


def _prefixes(value: dict) -> list[str]:
    raw = json.dumps(value, ensure_ascii=True)  # ASCII: every escape kind appears
    return [raw[:end] for end in range(1, len(raw) + 1)]


@pytest.mark.parametrize("reply", [
    "Good morning. How can I help?",
    'She said "yes" \\ then left.\nNext line\ttab',
    "Café crème - 😀 done",
    "",
])
def test_every_prefix_decodes_to_a_growing_prefix_of_the_reply(reply):
    args = {"action": "CHAT", "meeting": {"reply": "nested, not this", "title": "x"}, "reply": reply, "reply_type": "MESSAGE"}
    seen = ""
    for prefix in _prefixes(args):
        value = partial_string_field(prefix, "reply")
        if value is None:
            assert seen == ""  # it never disappears once it has started
            continue
        assert reply.startswith(value) and value.startswith(seen)
        seen = value
    assert seen == reply


def test_only_a_top_level_key_counts():
    assert partial_string_field('{"meeting": {"reply": "nested"}, "action": "CH', "reply") is None
    assert partial_string_field('{"note": "the \\"reply\\": key", "reply": "real', "reply") == "real"


def test_field_not_started_or_not_a_string():
    assert partial_string_field('{"action": "CHAT", "rep', "reply") is None
    assert partial_string_field('{"reply":', "reply") is None
    assert partial_string_field('{"reply": 42}', "reply") is None
    assert partial_string_field("", "reply") is None


def test_incomplete_escapes_are_held_back():
    assert partial_string_field('{"reply": "a\\', "reply") == "a"
    assert partial_string_field('{"reply": "a\\u00', "reply") == "a"
    assert partial_string_field('{"reply": "a\\u00e9', "reply") == "aé"
    assert partial_string_field('{"reply": "a\\ud83d', "reply") == "a"  # half an emoji
    assert partial_string_field('{"reply": "a\\ud83d\\ude00', "reply") == "a😀"
    assert partial_string_field('{"reply": "a\\\\', "reply") == "a\\"  # an escaped backslash is complete
