from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from openai import BadRequestError, RateLimitError

from src.llm import OpenAIChatClient


def _fake_response(content: str = "done", tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _http_error(status_code: int, message: str):
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(status_code, request=request)
    if status_code == 400:
        return BadRequestError(message, response=response, body=None)
    return RateLimitError(message, response=response, body=None)


class _FakeCompletions:
    def __init__(self, side_effects):
        self.side_effects = list(side_effects)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        effect = self.side_effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect


def _client_with(side_effects) -> tuple[OpenAIChatClient, _FakeCompletions]:
    completions = _FakeCompletions(side_effects)
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    llm = OpenAIChatClient(model="gpt-5.6-luna")
    llm._client = fake_client
    return llm, completions


@pytest.mark.asyncio
async def test_reasoning_effort_conflict_is_retried_and_succeeds():
    error = _http_error(
        400,
        "Function tools with reasoning_effort are not supported for gpt-5.6-luna in "
        "/v1/chat/completions. To use function tools, use /v1/responses or set "
        "reasoning_effort to 'none'.",
    )
    llm, completions = _client_with([error, _fake_response("Created the task.")])

    turn = await llm.complete(system="sys", messages=[{"role": "user", "content": "hi"}], tools=[{"type": "function"}])

    assert turn.content == "Created the task."
    assert len(completions.calls) == 2
    assert "reasoning_effort" not in completions.calls[0]
    assert completions.calls[1]["reasoning_effort"] == "none"


@pytest.mark.asyncio
async def test_unrelated_bad_request_is_not_retried():
    error = _http_error(400, "Invalid model 'gpt-5.6-luna'.")
    llm, completions = _client_with([error])

    with pytest.raises(RuntimeError, match="OpenAI request failed"):
        await llm.complete(system="sys", messages=[{"role": "user", "content": "hi"}], tools=[{"type": "function"}])

    assert len(completions.calls) == 1


@pytest.mark.asyncio
async def test_other_api_errors_become_runtime_error_not_raw_500():
    error = _http_error(429, "Rate limit exceeded.")
    llm, _ = _client_with([error])

    with pytest.raises(RuntimeError, match="OpenAI request failed"):
        await llm.complete(system="sys", messages=[{"role": "user", "content": "hi"}], tools=[])


def _chunk(content=None, tool_calls=None):
    from openai.types.chat import ChatCompletionChunk

    return ChatCompletionChunk.model_validate(
        {
            "id": "chunk",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "gpt-5.6-luna",
            "choices": [{"index": 0, "delta": {"content": content, "tool_calls": tool_calls}, "finish_reason": None}],
        }
    )


class _FakeStream:
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for chunk in self.chunks:
            yield chunk


@pytest.mark.asyncio
async def test_stream_complete_forwards_text_and_reassembles_tool_calls():
    chunks = [
        _chunk(content="Let me "),
        _chunk(content="check."),
        _chunk(tool_calls=[{"index": 0, "id": "call-1", "type": "function", "function": {"name": "delegate_to_agent", "arguments": '{"agent_'}}]),
        _chunk(tool_calls=[{"index": 0, "function": {"arguments": 'name": "sales_agent"}'}}]),
        _chunk(tool_calls=[{"index": 1, "id": "call-2", "type": "function", "function": {"name": "ask_clarifying_question", "arguments": "{}"}}]),
    ]
    llm, completions = _client_with([_FakeStream(chunks)])
    seen: list[str] = []

    async def on_text(text: str) -> None:
        seen.append(text)

    turn = await llm.stream_complete(system="sys", messages=[{"role": "user", "content": "hi"}], tools=[{"type": "function"}], on_text=on_text)

    assert completions.calls[0]["stream"] is True
    assert seen == ["Let me ", "check."]
    assert turn.content == "Let me check."
    assert [(c.id, c.name, c.arguments) for c in turn.tool_calls] == [
        ("call-1", "delegate_to_agent", {"agent_name": "sales_agent"}),
        ("call-2", "ask_clarifying_question", {}),
    ]
