from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from .activity import EventSink
from .config import settings


@dataclass
class LLMToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMTurn:
    content: str | None
    tool_calls: list[LLMToolCall] = field(default_factory=list)


class LLMRateLimitError(RuntimeError):
    """The provider rate-limited the request; callers may surface a retryable 429."""


class LLMRequestRejected(RuntimeError):
    """The provider refused this request as invalid (HTTP 400): for example an image it
    cannot read, or a conversation that is too long. Sending it again cannot succeed."""


TextSink = Callable[[str], Awaitable[None]]
# (tool name, the tool call's arguments received so far - an unfinished JSON object)
ToolArgumentsSink = Callable[[str, str], Awaitable[None]]


class LLMClient(Protocol):
    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        force_tool: str | None = None,
    ) -> LLMTurn: ...


class OpenAIChatClient:
    """Thin wrapper around the OpenAI Chat Completions API using native tool calling."""

    def __init__(self, model: str | None = None) -> None:
        self._model = model or settings.openai_model
        self._client = None

    @property
    def configured(self) -> bool:
        return settings.llm_configured

    def _get_client(self):
        if self._client is None:
            if not settings.llm_configured:
                raise RuntimeError(
                    "OPENAI_API_KEY is not configured. Set it in .env to enable live agent runs."
                )
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        return self._client

    def _request(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        force_tool: str | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = (
                {"type": "function", "function": {"name": force_tool}} if force_tool else "auto"
            )
        return kwargs

    async def _create(self, kwargs: dict[str, Any]):
        client = self._get_client()

        from openai import APIError, BadRequestError, RateLimitError

        try:
            return await client.chat.completions.create(**kwargs)
        except BadRequestError as exc:
            if kwargs.get("tools") and "reasoning_effort" in str(exc):
                # Some reasoning-capable models (e.g. the gpt-5 family) default to a
                # reasoning_effort that's incompatible with function tools on
                # /v1/chat/completions - the API's own error tells us to retry with it
                # explicitly disabled, so do that once instead of surfacing a 500.
                try:
                    return await client.chat.completions.create(**kwargs, reasoning_effort="none")
                except BadRequestError as retry_exc:
                    raise LLMRequestRejected(f"OpenAI request failed: {retry_exc}") from retry_exc
                except APIError as retry_exc:
                    raise RuntimeError(f"OpenAI request failed: {retry_exc}") from retry_exc
            raise LLMRequestRejected(f"OpenAI request failed: {exc}") from exc
        except RateLimitError as exc:
            raise LLMRateLimitError(f"OpenAI request failed: {exc}") from exc
        except APIError as exc:
            raise RuntimeError(f"OpenAI request failed: {exc}") from exc

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        force_tool: str | None = None,
    ) -> LLMTurn:
        response = await self._create(self._request(system, messages, tools, force_tool))
        message = response.choices[0].message
        calls = [
            LLMToolCall(id=tc.id, name=tc.function.name, arguments=json.loads(tc.function.arguments or "{}"))
            for tc in (message.tool_calls or [])
        ]
        return LLMTurn(content=message.content, tool_calls=calls)

    async def stream_complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: TextSink | None = None,
        force_tool: str | None = None,
        on_tool_arguments: ToolArgumentsSink | None = None,
    ) -> LLMTurn:
        """Same result as complete(), but hands each text fragment to `on_text` as it
        arrives. Tool calls arrive as fragments too and are reassembled by index;
        `on_tool_arguments` sees each call's arguments grow as they arrive."""
        from openai import APIError, RateLimitError

        stream = await self._create({**self._request(system, messages, tools, force_tool), "stream": True})
        content: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        try:
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    content.append(delta.content)
                    if on_text is not None:
                        await on_text(delta.content)
                for tc in delta.tool_calls or []:
                    slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                    slot["id"] = tc.id or slot["id"]
                    if tc.function is not None:
                        slot["name"] += tc.function.name or ""
                        slot["arguments"] += tc.function.arguments or ""
                        if on_tool_arguments is not None and tc.function.arguments:
                            await on_tool_arguments(slot["name"], slot["arguments"])
        except RateLimitError as exc:
            raise LLMRateLimitError(f"OpenAI request failed: {exc}") from exc
        except APIError as exc:
            raise RuntimeError(f"OpenAI request failed: {exc}") from exc
        finally:
            # Also on cancellation (client disconnect, timeout): free the connection.
            close = getattr(stream, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001 - never mask the real outcome
                    pass

        tool_calls = [
            LLMToolCall(id=slot["id"], name=slot["name"], arguments=json.loads(slot["arguments"] or "{}"))
            for _, slot in sorted(calls.items())
        ]
        return LLMTurn(content="".join(content) or None, tool_calls=tool_calls)


class TerminateLoop(Exception):
    """Raised by an execute_tool callback to end the loop immediately with a final answer."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


ExecuteTool = Callable[[str, dict[str, Any]], Awaitable[tuple[str, Any]]]


async def _model_turn(
    client: LLMClient,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    iteration: int,
    on_event: EventSink | None,
) -> LLMTurn:
    """One model call. With an event sink it is announced as `model_turn`, and its text
    is streamed as `text_delta` events when the client supports streaming."""
    if on_event is None:
        return await client.complete(system=system, messages=messages, tools=tools)
    await on_event("model_turn", {"iteration": iteration})
    stream = getattr(client, "stream_complete", None)
    if stream is None:
        return await client.complete(system=system, messages=messages, tools=tools)

    streamed = False

    async def on_text(text: str) -> None:
        nonlocal streamed
        streamed = True
        await on_event("text_delta", {"text": text})

    turn = await stream(system=system, messages=messages, tools=tools, on_text=on_text)
    if turn.tool_calls and streamed:
        # Text sent alongside a tool call is preamble, not the answer - tell the
        # client to discard what it has shown so far.
        await on_event("text_reset", {})
    return turn


async def run_tool_use_loop(
    client: LLMClient,
    system: str,
    user_message: str | list[dict[str, Any]],
    tool_specs: list[dict[str, Any]],
    execute_tool: ExecuteTool,
    max_iterations: int = 6,
    on_event: EventSink | None = None,
) -> tuple[str, list[Any]]:
    """Standard Claude/OpenAI-style tool-use loop: call model, execute requested tools,
    feed results back, repeat until the model returns a final text answer or the
    max-tool-calls safety cap is hit. Shared by every agent and the orchestrator.

    `on_event` is only for a streamed chat turn; without it the loop behaves exactly
    as before and never uses the streaming API.
    """
    messages: list[dict[str, Any]] = [{"role": "user", "content": user_message}]
    raw_results: list[Any] = []

    for iteration in range(max_iterations):
        turn = await _model_turn(client, system, messages, tool_specs, iteration, on_event)
        if not turn.tool_calls:
            return turn.content or "", raw_results

        messages.append(
            {
                "role": "assistant",
                "content": turn.content,
                "tool_calls": [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                    }
                    for c in turn.tool_calls
                ],
            }
        )

        outcomes = await asyncio.gather(*(execute_tool(c.name, c.arguments) for c in turn.tool_calls))

        for call, (content_str, raw) in zip(turn.tool_calls, outcomes):
            raw_results.append(raw)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": content_str})

    final = await _model_turn(client, system, messages, [], max_iterations, on_event)
    return final.content or "Reached the maximum number of actions for this task.", raw_results
