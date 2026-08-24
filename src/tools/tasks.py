from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateTaskInput(_Strict):
    title: str = Field(description="Short, actionable task title")
    description: str | None = Field(default=None, description="Additional detail/context for the task")
    due_date: str | None = Field(default=None, description="ISO 8601 date/time this task is due, if known")


class AssignTaskInput(_Strict):
    id: str = Field(description="Existing task id")
    assignee: str = Field(description="Name of the person this task is assigned to")


class CompleteTaskInput(_Strict):
    id: str = Field(description="Existing task id to mark complete")


class ListOpenTasksInput(_Strict):
    pass


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def create_task(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("task"), "status": "open", "organization_id": ctx.organization_id}
        store.add("tasks", row)
        return ToolResult(True, row, display_message=f"Created task: {args['title']}.")

    def assign_task(args: dict, ctx: ToolContext) -> ToolResult:
        row = store.update("tasks", ctx, args["id"], {"assignee": args["assignee"]})
        if not row:
            return ToolResult(False, error=f"Task {args['id']} not found.")
        return ToolResult(True, row, display_message=f"Assigned task {args['id']} to {args['assignee']}.")

    def complete_task(args: dict, ctx: ToolContext) -> ToolResult:
        row = store.update("tasks", ctx, args["id"], {"status": "completed"})
        if not row:
            return ToolResult(False, error=f"Task {args['id']} not found.")
        return ToolResult(True, row, display_message=f"Completed task {args['id']}.")

    def list_open_tasks(args: dict, ctx: ToolContext) -> ToolResult:
        rows = [r for r in store.find("tasks", ctx) if r.get("status") != "completed"]
        return ToolResult(True, rows, display_message=f"Found {len(rows)} open task(s).")

    return [
        AgentTool("tasks.create_task", "Create a new internal or work task.", "tasks", CreateTaskInput, create_task),
        AgentTool("tasks.assign_task", "Assign an existing task to a team member.", "tasks", AssignTaskInput, assign_task),
        AgentTool("tasks.complete_task", "Mark an existing task as completed.", "tasks", CompleteTaskInput, complete_task),
        AgentTool("tasks.list_open_tasks", "List all open (non-completed) tasks. Read-only.", "tasks", ListOpenTasksInput, list_open_tasks, read_only=True),
    ]
