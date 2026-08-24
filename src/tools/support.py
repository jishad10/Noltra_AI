from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore

TicketPriority = Literal["low", "medium", "high", "urgent"]
TicketStatus = Literal["open", "in_progress", "waiting_on_customer", "resolved"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateTicketInput(_Strict):
    subject: str = Field(description="Short summary of the customer issue")
    description: str = Field(description="Full description of the issue")
    priority: TicketPriority = Field(default="medium")


class UpdateTicketStatusInput(_Strict):
    id: str = Field(description="Existing ticket id")
    status: TicketStatus


class ListTicketsInput(_Strict):
    status: TicketStatus | None = Field(default=None, description="Filter by status; omit for all")


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def create_ticket(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("ticket"), "status": "open", "organization_id": ctx.organization_id}
        store.add("tickets", row)
        return ToolResult(True, row, display_message=f"Created support ticket: {args['subject']} (priority {row['priority']}).")

    def update_ticket_status(args: dict, ctx: ToolContext) -> ToolResult:
        row = store.update("tickets", ctx, args["id"], {"status": args["status"]})
        if not row:
            return ToolResult(False, error=f"Ticket {args['id']} not found.")
        return ToolResult(True, row, display_message=f"Updated ticket {args['id']} to {args['status']}.")

    def list_tickets(args: dict, ctx: ToolContext) -> ToolResult:
        rows = store.find("tickets", ctx)
        if args.get("status"):
            rows = [r for r in rows if r.get("status") == args["status"]]
        return ToolResult(True, rows, display_message=f"Found {len(rows)} ticket(s).")

    return [
        AgentTool("support.create_ticket", "Create a customer support ticket.", "support", CreateTicketInput, create_ticket),
        AgentTool("support.update_ticket_status", "Update a support ticket's status.", "support", UpdateTicketStatusInput, update_ticket_status),
        AgentTool("support.list_tickets", "List support tickets, optionally filtered by status. Read-only.", "support", ListTicketsInput, list_tickets, read_only=True),
    ]
