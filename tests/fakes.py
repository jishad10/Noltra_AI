from __future__ import annotations

from itertools import count
from typing import Any

from src.llm import LLMTurn, LLMToolCall

_ids = count(1)


def tool_call(name: str, arguments: dict[str, Any]) -> LLMToolCall:
    return LLMToolCall(id=f"call-{next(_ids)}", name=name, arguments=arguments)


class ScriptedLLM:
    """Deterministic stand-in for an OpenAI/Anthropic tool-use client in tests.

    Construct with a list of LLMTurn objects; each call to `.complete()` pops the
    next scripted turn off the front of the queue, in the exact order the real
    orchestrator/agent tool-use loop would issue them.
    """

    def __init__(self, script: list[LLMTurn]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        force_tool: str | None = None,
    ) -> LLMTurn:
        self.calls.append({"system": system, "messages": messages, "tools": tools, "force_tool": force_tool})
        if not self.script:
            raise AssertionError("ScriptedLLM ran out of scripted turns")
        return self.script.pop(0)


class StreamingScriptedLLM(ScriptedLLM):
    """ScriptedLLM that also supports `stream_complete`, emitting each scripted turn's
    content word by word the way a streaming provider would."""

    async def stream_complete(self, *, system, messages, tools, on_text, force_tool=None) -> LLMTurn:
        turn = await self.complete(system=system, messages=messages, tools=tools, force_tool=force_tool)
        for word in turn.content.split(" ") if turn.content else []:
            await on_text(word + " ")
        return turn
