from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .backend import proposal_only, user_get
from .base import AgentTool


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
    search: str | None = Field(default=None, description="Text to search in task titles")
    status_group: Literal["PENDING", "IN_PROGRESS", "OVERDUE"] = Field(default="PENDING", description="Which open tasks to list")
    contact_id: str | None = Field(default=None, description="Only tasks linked to this Noltra contact id")
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)


def build_tools() -> list[AgentTool]:
    def list_open_tasks(args: dict, ctx: ToolContext) -> ToolResult:
        data = user_get(ctx, "/api/v1/tasks", {
            "search": args.get("search"),
            "statusGroup": args.get("status_group", "PENDING"),
            "contactId": args.get("contact_id"),
            "page": args.get("page", 1),
            "limit": args.get("limit", 20),
        })
        pagination = data.get("pagination", {}) if isinstance(data, dict) and isinstance(data.get("pagination"), dict) else {}
        total = pagination.get("total", len(data.get("items", [])) if isinstance(data, dict) else 0)
        return ToolResult(True, data, display_message=f"Found {total} open task(s) in Noltra.")

    return [
        AgentTool("tasks.create_task", "Propose a new task (requires organizer approval).", "tasks", CreateTaskInput, proposal_only("Creating a task")),
        AgentTool("tasks.assign_task", "Propose assigning an existing task (requires organizer approval).", "tasks", AssignTaskInput, proposal_only("Assigning a task")),
        AgentTool("tasks.complete_task", "Propose marking a task completed (requires organizer approval).", "tasks", CompleteTaskInput, proposal_only("Completing a task")),
        AgentTool("tasks.list_open_tasks", "List the organization's real open tasks in Noltra. Read-only.", "tasks", ListOpenTasksInput, list_open_tasks, read_only=True),
    ]
