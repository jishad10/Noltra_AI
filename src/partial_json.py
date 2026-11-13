"""Read one string field out of a JSON object that is still arriving.

A streamed tool call delivers its arguments as fragments of one JSON object, for
example `{"action":"CHAT","reply":"I found Am`. `partial_string_field` returns the
decoded text of a top-level string field so far ("I found Am"), or None while the
field has not started. The value only ever grows as more fragments arrive: an
escape sequence that is not complete yet is held back until it is.
"""

from __future__ import annotations

import json
import re

_WHITESPACE = " \t\r\n"
# A trailing `\u` escape with fewer than four hex digits, or a high surrogate whose
# low half has not arrived yet. Group 1 is the run of backslashes before the `u`.
_PARTIAL_UNICODE = re.compile(r"(\\+)u[0-9a-fA-F]{0,3}$")
_HIGH_SURROGATE = re.compile(r"(\\+)u[dD][89abAB][0-9a-fA-F]{2}$")


def _string_end(text: str, start: int) -> int:
    """Index of the quote closing the string that starts at `start`, or len(text)."""
    i, n = start, len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return i
        i += 1
    return n


def _complete_escapes(raw: str) -> str:
    """`raw` without trailing escape sequences that are still incomplete - repeated,
    since dropping a partial `\\u` can uncover a high surrogate without its pair."""
    while True:
        trimmed = raw
        if (len(trimmed) - len(trimmed.rstrip("\\"))) % 2:
            trimmed = trimmed[:-1]
        for pattern in (_PARTIAL_UNICODE, _HIGH_SURROGATE):
            match = pattern.search(trimmed)
            if match and len(match.group(1)) % 2:
                trimmed = trimmed[: match.start() + len(match.group(1)) - 1]
        if trimmed == raw:
            return raw
        raw = trimmed


def _decode(raw: str) -> str | None:
    try:
        value = json.loads(f'"{_complete_escapes(raw)}"')
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def partial_string_field(text: str, field: str) -> str | None:
    """The (possibly unfinished) value of top-level string `field` in `text`."""
    depth, i, n = 0, 0, len(text)
    while i < n:
        char = text[i]
        if char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
        elif char == '"':
            end = _string_end(text, i + 1)
            if end >= n:
                return None  # an unfinished key or value that is not `field`
            if depth == 1:
                k = end + 1
                while k < n and text[k] in _WHITESPACE:
                    k += 1
                if k < n and text[k] == ":" and _decode(text[i + 1:end]) == field:
                    k += 1
                    while k < n and text[k] in _WHITESPACE:
                        k += 1
                    if k >= n:
                        return None
                    if text[k] != '"':
                        return None  # not a string
                    return _decode(text[k + 1:_string_end(text, k + 1)])
            i = end
        i += 1
    return None
