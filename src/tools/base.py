from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from ..types import ToolCallLog, ToolContext, ToolResult


def openai_safe_name(name: str) -> str:
    """OpenAI function names must match ^[a-zA-Z0-9_-]+$ - our tool names use dots
    (e.g. 'tasks.create_task') to mirror the doc's provider.action convention."""
    return name.replace(".", "__")


@dataclass
class AgentTool:
    """Mirrors the AgentTool interface from the build instructions (Zod -> Pydantic)."""

    name: str
    description: str
    category: str
    input_model: type[BaseModel]
    execute_fn: Callable[[dict[str, Any], ToolContext], ToolResult]
    requires_confirmation: bool = False
    read_only: bool = False

    def json_schema(self) -> dict:
        schema = self.input_model.model_json_schema()
        schema.pop("title", None)
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        schema["additionalProperties"] = False
        return schema

    def openai_tool_spec(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": openai_safe_name(self.name),
                "description": self.description,
                "parameters": self.json_schema(),
            },
        }

    def validate(self, args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        try:
            model = self.input_model.model_validate(args)
        except ValidationError as exc:
            details = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}" for e in exc.errors())
            return None, details
        return model.model_dump(exclude_none=True), None


class ToolRegistry:
    """Central tool registry: registers, scopes-per-agent, validates, executes, and logs."""

    def __init__(self) -> None:
        self._tools: dict[str, AgentTool] = {}
        self._by_openai_name: dict[str, str] = {}
        self.logs: list[ToolCallLog] = []

    def register(self, tool: AgentTool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool
        self._by_openai_name[openai_safe_name(tool.name)] = tool.name

    def get(self, name: str) -> AgentTool:
        return self._tools[name]

    def resolve_name(self, name: str) -> str:
        """Accepts either the internal dotted tool name or its OpenAI-safe form."""
        return name if name in self._tools else self._by_openai_name.get(name, name)

    def all_tools(self) -> list[AgentTool]:
        return list(self._tools.values())

    def get_tools_for_categories(self, categories: tuple[str, ...], read_only_only: bool = False) -> list[AgentTool]:
        return [
            t
            for t in self._tools.values()
            if t.category in categories and (not read_only_only or t.read_only)
        ]

    def openai_tools_for_categories(self, categories: tuple[str, ...], read_only_only: bool = False) -> list[dict]:
        return [t.openai_tool_spec() for t in self.get_tools_for_categories(categories, read_only_only)]

    def invoke(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        confirmed: bool = False,
    ) -> ToolResult:
        return self.invoke_logged(name, args, ctx, confirmed)[0]

    def invoke_logged(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        confirmed: bool = False,
    ) -> tuple[ToolResult, ToolCallLog]:
        """invoke() that also returns this call's own log entry. Use it when calls run
        in worker threads, where `logs[-1]` may belong to a concurrent call."""
        name = self.resolve_name(name)
        tool = self._tools[name]
        started = time.perf_counter()

        clean_args, error = tool.validate(args)
        if error:
            result = ToolResult(False, error=f"Invalid arguments: {error}")
        elif tool.requires_confirmation and not confirmed:
            result = ToolResult(
                False,
                error="Confirmation required",
                display_message=f"Please confirm before I do this: {tool.description}",
            )
        else:
            try:
                result = tool.execute_fn(clean_args or {}, ctx)
            except Exception as exc:  # noqa: BLE001 - tool execution boundary
                result = ToolResult(False, error=str(exc))

        duration_ms = (time.perf_counter() - started) * 1000
        log = ToolCallLog(
            tool_name=name,
            organization_id=ctx.organization_id,
            agent_name=ctx.agent_name,
            request_id=ctx.request_id,
            input=args,
            success=result.success,
            duration_ms=duration_ms,
        )
        self.logs.append(log)
        return result, log
