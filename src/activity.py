"""Progress events for a streamed chat turn (POST /api/v1/chat).

The orchestrator and agents report what they are doing through an EventSink so a
client can show it while the turn runs. Events never carry tool arguments or tool
output - only who is working and a plain-language label for what they are doing.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

EventSink = Callable[[str, dict[str, Any]], Awaitable[None]]

ORCHESTRATOR = "orchestrator"
ORCHESTRATOR_DISPLAY_NAME = "Laura"

_TOOL_LABELS = {
    "calendar.create_event": "Creating a calendar event",
    "calendar.list_connections": "Checking connected calendars",
    "calendar.set_default": "Setting the default calendar",
    "calendar.list_events": "Looking through calendar events",
    "calendar.get_event": "Opening a calendar event",
    "calendar.update_event": "Updating a calendar event",
    "calendar.find_availability": "Checking calendar availability",
    "crm.create_contact": "Adding a contact",
    "crm.update_contact": "Updating a contact",
    "crm.log_interaction": "Logging an interaction",
    "crm.create_deal": "Creating a deal",
    "crm.update_deal_stage": "Moving a deal to a new stage",
    "crm.list_deals": "Reviewing the deal pipeline",
    "crm.list_contacts": "Looking through contacts",
    "email.draft_message": "Drafting an email",
    "email.send_message": "Sending an email",
    "meta.get_connection": "Checking the Facebook/Instagram connection",
    "meta.get_page_posts": "Reading recent page posts",
    "meta.get_page_insights": "Pulling page performance insights",
    "meta.get_page_overview": "Pulling the page overview",
    "meta.get_post_comments": "Reading post comments",
    "meta.get_page_messages": "Reading page messages",
    "reminders.schedule_reminder": "Scheduling a reminder",
    "support.create_ticket": "Creating a support ticket",
    "support.update_ticket_status": "Updating a support ticket",
    "support.list_tickets": "Reviewing support tickets",
    "tasks.create_task": "Creating a task",
    "tasks.assign_task": "Assigning a task",
    "tasks.complete_task": "Completing a task",
    "tasks.list_open_tasks": "Reviewing open tasks",
}


async def ignore_events(event: str, data: dict[str, Any]) -> None:
    return None


def tool_label(tool_name: str) -> str:
    return _TOOL_LABELS.get(tool_name, f"Using {tool_name}")


def activity(stage: str, agent: str, agent_display_name: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"stage": stage, "agent": agent, "agent_display_name": agent_display_name, "message": message, **extra}
