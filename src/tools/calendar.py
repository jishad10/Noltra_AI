from __future__ import annotations

from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from src.config import settings

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateEventInput(_Strict):
    title: str = Field(description="Event title")
    start_time: str = Field(description="ISO 8601 start date/time")
    end_time: str = Field(description="ISO 8601 end date/time")
    description: str | None = Field(default=None, description="Event description")
    attendees: list[str] = Field(default_factory=list, description="Names/emails of attendees")
    timezone: str | None = Field(default=None, description="IANA timezone, for example Asia/Dhaka")
    reminder_minutes_before_start: int | None = Field(default=None, ge=0, description="Reminder lead time in minutes")


class ListConnectionsInput(_Strict):
    pass


class SetDefaultInput(_Strict):
    provider: Literal["GOOGLE_CALENDAR", "OUTLOOK_CALENDAR"] = Field(description="Calendar provider to make the organization default")


class ListEventsInput(_Strict):
    page: int = Field(default=1, ge=1, description="Page number")
    limit: int = Field(default=20, ge=1, description="Maximum number of events")
    provider: Literal["GOOGLE_CALENDAR", "OUTLOOK_CALENDAR"] | None = None
    status: Literal["CREATING", "SCHEDULED", "FAILED", "CANCELLED"] | None = None
    from_time: str | None = Field(default=None, description="ISO 8601 range start")
    to_time: str | None = Field(default=None, description="ISO 8601 range end")


class EventIdInput(_Strict):
    event_id: str = Field(description="Platform-managed calendar event id")


class UpdateEventInput(EventIdInput):
    title: str | None = Field(default=None, description="Event title")
    description: str | None = Field(default=None, description="Event description")
    start_time: str | None = Field(default=None, description="ISO 8601 start date/time")
    end_time: str | None = Field(default=None, description="ISO 8601 end date/time")
    attendees: list[str] | None = Field(default=None, description="Names/emails of attendees")
    timezone: str | None = Field(default=None, description="IANA timezone, for example Asia/Dhaka")
    reminder_minutes_before_start: int | None = Field(default=None, ge=0, description="Reminder lead time in minutes")


class FindAvailabilityInput(_Strict):
    date: str = Field(description="ISO 8601 date to check availability on")
    duration_minutes: int = Field(default=30, description="Desired meeting length in minutes")


def _require_token(ctx: ToolContext) -> str:
    if not ctx.access_token:
        raise ValueError("No authenticated calendar session for this request - send a valid Bearer token.")
    return ctx.access_token


def _backend_request(method: str, path: str, token: str, *, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None) -> Any:
    url = f"{settings.backend_api_url.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    clean_params = {key: value for key, value in (params or {}).items() if value is not None}
    request_kwargs: dict[str, Any] = {
        "headers": headers,
        "params": clean_params,
        "timeout": 30.0,
    }
    # httpx.get() does not accept a `json` keyword. Only requests with an
    # actual JSON body should receive it.
    if body is not None:
        request_kwargs["json"] = body
    try:
        response = getattr(httpx, method)(url, **request_kwargs)
    except httpx.RequestError as exc:
        raise ValueError("Could not reach the calendar backend.") from exc

    try:
        response_body = response.json()
    except ValueError:
        response_body = {"message": response.text}
    if response.status_code >= 400:
        detail = (response_body.get("message") or response_body.get("error")) if isinstance(response_body, dict) else response_body
        raise ValueError(str(detail) if detail else f"Backend request failed ({response.status_code}).")
    return response_body


def _event_body(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": args.get("title"),
        "description": args.get("description"),
        "startTime": args.get("start_time"),
        "endTime": args.get("end_time"),
        "attendees": args.get("attendees"),
        "timezone": args.get("timezone"),
        "reminderMinutesBeforeStart": args.get("reminder_minutes_before_start"),
    }


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def list_connections(args: dict, ctx: ToolContext) -> ToolResult:
        data = _backend_request("get", "/api/v1/calendar/connections", _require_token(ctx))
        return ToolResult(True, data, display_message="Retrieved calendar connections.")

    def set_default(args: dict, ctx: ToolContext) -> ToolResult:
        data = _backend_request("patch", "/api/v1/calendar/default", _require_token(ctx), body={"provider": args["provider"]})
        return ToolResult(True, data, display_message=f"Set {args['provider']} as the default calendar.")

    def create_event(args: dict, ctx: ToolContext) -> ToolResult:
        data = _backend_request("post", "/api/v1/calendar/events", _require_token(ctx), body=_event_body(args))
        return ToolResult(True, data, display_message=f"Scheduled '{args['title']}' at {args['start_time']}.")

    def list_events(args: dict, ctx: ToolContext) -> ToolResult:
        data = _backend_request(
            "get",
            "/api/v1/calendar/events",
            _require_token(ctx),
            params={"page": args["page"], "limit": args["limit"], "provider": args.get("provider"), "status": args.get("status"), "from": args.get("from_time"), "to": args.get("to_time")},
        )
        return ToolResult(True, data, display_message="Retrieved calendar events.")

    def get_event(args: dict, ctx: ToolContext) -> ToolResult:
        data = _backend_request("get", f"/api/v1/calendar/events/{args['event_id']}", _require_token(ctx))
        return ToolResult(True, data, display_message=f"Retrieved calendar event {args['event_id']}.")

    def update_event(args: dict, ctx: ToolContext) -> ToolResult:
        body = {key: value for key, value in _event_body(args).items() if value is not None}
        data = _backend_request("patch", f"/api/v1/calendar/events/{args['event_id']}", _require_token(ctx), body=body)
        return ToolResult(True, data, display_message=f"Updated calendar event {args['event_id']}.")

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
        AgentTool("calendar.list_connections", "List connected Google and Outlook calendars. Read-only.", "calendar", ListConnectionsInput, list_connections, read_only=True),
        AgentTool("calendar.set_default", "Select the organization's default calendar provider.", "calendar", SetDefaultInput, set_default),
        AgentTool("calendar.list_events", "List platform-managed calendar events. Read-only.", "calendar", ListEventsInput, list_events, read_only=True),
        AgentTool("calendar.get_event", "Get a platform-managed calendar event. Read-only.", "calendar", EventIdInput, get_event, read_only=True),
        AgentTool("calendar.update_event", "Update a platform-managed calendar event.", "calendar", UpdateEventInput, update_event),
        AgentTool("calendar.find_availability", "Check calendar availability on a given date. Read-only.", "calendar", FindAvailabilityInput, find_availability, read_only=True),
    ]
