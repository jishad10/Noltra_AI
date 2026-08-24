from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScheduleReminderInput(_Strict):
    text: str = Field(description="What to be reminded about")
    when: str = Field(description="ISO 8601 date/time, or a relative description such as 'in 5 business days'")
    related_entity_id: str | None = Field(default=None, description="Id of the deal/contact/task this reminder relates to")


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def schedule_reminder(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("reminder"), "organization_id": ctx.organization_id}
        store.add("reminders", row)
        return ToolResult(True, row, display_message=f"Scheduled reminder: {args['text']} ({args['when']}).")

    return [
        AgentTool("reminders.schedule_reminder", "Schedule a follow-up reminder tied to a deal, contact, or task.", "reminders", ScheduleReminderInput, schedule_reminder),
    ]
