from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore

DealStage = Literal["new", "qualified", "proposal", "negotiation", "won", "lost"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateContactInput(_Strict):
    name: str = Field(description="Full name of the lead or customer contact")
    email: str | None = Field(default=None, description="Contact email address")
    phone: str | None = Field(default=None, description="Contact phone number")
    notes: str | None = Field(default=None, description="Any relevant notes about this contact")


class UpdateContactInput(_Strict):
    id: str = Field(description="Existing contact id")
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    notes: str | None = None


class LogInteractionInput(_Strict):
    contact_id: str = Field(description="Contact this interaction relates to")
    note: str = Field(description="Summary of the call/meeting/conversation")
    channel: str | None = Field(default=None, description="e.g. call, email, meeting")


class CreateDealInput(_Strict):
    name: str = Field(description="Deal/opportunity name, e.g. the account or project name")
    value: float = Field(description="Estimated deal value")
    contact_id: str | None = Field(default=None, description="Primary contact id for this deal")
    stage: DealStage = Field(default="new")


class UpdateDealStageInput(_Strict):
    id: str = Field(description="Existing deal id")
    stage: DealStage


class ListDealsInput(_Strict):
    stage: DealStage | None = Field(default=None, description="Filter by stage; omit for all stages")


class ListContactsInput(_Strict):
    pass


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def create_contact(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("contact"), "organization_id": ctx.organization_id}
        store.add("contacts", row)
        return ToolResult(True, row, display_message=f"Created contact {args['name']}.")

    def update_contact(args: dict, ctx: ToolContext) -> ToolResult:
        row = store.update("contacts", ctx, args["id"], args)
        if not row:
            return ToolResult(False, error=f"Contact {args['id']} not found.")
        return ToolResult(True, row, display_message=f"Updated contact {args['id']}.")

    def log_interaction(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("interaction"), "organization_id": ctx.organization_id}
        store.add("interactions", row)
        return ToolResult(True, row, display_message=f"Logged interaction with contact {args['contact_id']}.")

    def create_deal(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("deal"), "organization_id": ctx.organization_id}
        store.add("deals", row)
        return ToolResult(True, row, display_message=f"Created deal '{args['name']}' at stage {row['stage']}.")

    def update_deal_stage(args: dict, ctx: ToolContext) -> ToolResult:
        row = store.update("deals", ctx, args["id"], {"stage": args["stage"]})
        if not row:
            return ToolResult(False, error=f"Deal {args['id']} not found.")
        return ToolResult(True, row, display_message=f"Moved deal {args['id']} to {args['stage']}.")

    def list_deals(args: dict, ctx: ToolContext) -> ToolResult:
        rows = store.find("deals", ctx)
        if args.get("stage"):
            rows = [r for r in rows if r.get("stage") == args["stage"]]
        return ToolResult(True, rows, display_message=f"Found {len(rows)} deal(s).")

    def list_contacts(args: dict, ctx: ToolContext) -> ToolResult:
        rows = store.find("contacts", ctx)
        return ToolResult(True, rows, display_message=f"Found {len(rows)} contact(s).")

    return [
        AgentTool("crm.create_contact", "Create a new lead or customer contact record.", "crm", CreateContactInput, create_contact),
        AgentTool("crm.update_contact", "Update fields on an existing contact.", "crm", UpdateContactInput, update_contact),
        AgentTool("crm.log_interaction", "Record a call, meeting, or conversation against a contact.", "crm", LogInteractionInput, log_interaction),
        AgentTool("crm.create_deal", "Create a new sales opportunity/deal.", "crm", CreateDealInput, create_deal),
        AgentTool("crm.update_deal_stage", "Move a deal to a new pipeline stage.", "crm", UpdateDealStageInput, update_deal_stage),
        AgentTool("crm.list_deals", "List deals, optionally filtered by stage. Read-only.", "crm", ListDealsInput, list_deals, read_only=True),
        AgentTool("crm.list_contacts", "List all contacts. Read-only.", "crm", ListContactsInput, list_contacts, read_only=True),
    ]
