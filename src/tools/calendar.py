from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateEventInput(_Strict):
    title: str = Field(description="Event title")
    start: str = Field(description="ISO 8601 start date/time")
    end: str | None = Field(default=None, description="ISO 8601 end date/time")
    attendees: list[str] = Field(default_factory=list, description="Names/emails of attendees")


class FindAvailabilityInput(_Strict):
    date: str = Field(description="ISO 8601 date to check availability on")
    duration_minutes: int = Field(default=30, description="Desired meeting length in minutes")


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def create_event(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("event"), "organization_id": ctx.organization_id}
        store.add("events", row)
        return ToolResult(True, row, display_message=f"Scheduled '{args['title']}' at {args['start']}.")

    def find_availability(args: dict, ctx: ToolContext) -> ToolResult:
        existing = [e for e in store.find("events", ctx) if e.get("start", "").startswith(args["date"])]
        available = len(existing) == 0
        return ToolResult(
            True,
            {"date": args["date"], "duration_minutes": args["duration_minutes"], "available": available, "existing_events": len(existing)},
            display_message=f"{'Open' if available else 'Busy'} on {args['date']} ({len(existing)} existing event(s)).",
        )

    return [
        AgentTool("calendar.create_event", "Create a calendar event/meeting.", "calendar", CreateEventInput, create_event),
        AgentTool("calendar.find_availability", "Check calendar availability on a given date. Read-only.", "calendar", FindAvailabilityInput, find_availability, read_only=True),
    ]
