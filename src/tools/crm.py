from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .backend import proposal_only, user_get
from .base import AgentTool

LeadStatus = Literal["NEW", "CONTACTED", "QUALIFIED", "PROPOSAL", "HOT_LEAD", "NEGOTIATION", "CLOSED_WON", "CLOSED_LOST"]
CrmProvider = Literal["HUBSPOT", "SALESFORCE"]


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


class UpdateDealStageInput(_Strict):
    id: str = Field(description="Existing deal id")
    stage: str = Field(description="New pipeline stage")


class ListContactsInput(_Strict):
    search: str | None = Field(default=None, description="Name, email, phone, company, job title, location or tag to search for")
    status: Literal["ACTIVE", "ARCHIVED"] | None = Field(default=None, description="Omit for all contacts")
    lead_status: LeadStatus | None = None
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)


class GetContactInput(_Strict):
    contact_id: str = Field(description="Contact id returned by crm.list_contacts")


class ListDealsInput(_Strict):
    provider: CrmProvider | None = Field(default=None, description="CRM to read; omit for every connected CRM")
    open_only: bool = Field(default=True, description="Only open deals (default)")
    not_updated_for_days: int | None = Field(default=None, ge=1, le=365, description="Only deals the CRM has not updated for this many days (stalled deals)")
    past_close_only: bool = Field(default=False, description="Only open deals whose close date has passed")
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)


def _pagination(data: object) -> dict:
    return data.get("pagination", {}) if isinstance(data, dict) and isinstance(data.get("pagination"), dict) else {}


def build_tools() -> list[AgentTool]:
    def list_contacts(args: dict, ctx: ToolContext) -> ToolResult:
        data = user_get(ctx, "/api/v1/contacts", {
            "search": args.get("search"),
            "status": args.get("status"),
            "leadStatus": args.get("lead_status"),
            "page": args.get("page", 1),
            "limit": args.get("limit", 20),
        })
        total = _pagination(data).get("total", len(data.get("items", [])) if isinstance(data, dict) else 0)
        query = f" matching '{args['search']}'" if args.get("search") else ""
        return ToolResult(True, data, display_message=f"Found {total} contact(s){query} in Noltra.")

    def get_contact(args: dict, ctx: ToolContext) -> ToolResult:
        data = user_get(ctx, f"/api/v1/contacts/{quote(args['contact_id'], safe='')}/workspace", {
            "taskLimit": 5, "meetingLimit": 5, "callLimit": 5, "noteLimit": 3, "fileLimit": 5,
        })
        return ToolResult(True, data, display_message="Loaded the contact's workspace.")

    def list_deals(args: dict, ctx: ToolContext) -> ToolResult:
        # The pipeline the CRM sync stores (the same deals the attention monitor watches),
        # with days since the CRM last changed each deal and whether its close date passed.
        data = user_get(ctx, "/api/v1/crm/deals", {
            "provider": args.get("provider"),
            "stageCategory": "OPEN" if args.get("open_only", True) else None,
            "notUpdatedForDays": args.get("not_updated_for_days"),
            "pastCloseOnly": "true" if args.get("past_close_only") else None,
            "page": args.get("page", 1),
            "limit": args.get("limit", 20),
        })
        total = _pagination(data).get("total", len(data.get("items", [])) if isinstance(data, dict) else 0)
        return ToolResult(True, data, display_message=f"Found {total} deal(s) in the synced CRM pipeline.")

    return [
        AgentTool("crm.create_contact", "Propose a new lead or customer contact (requires organizer approval).", "crm", CreateContactInput, proposal_only("Creating a contact")),
        AgentTool("crm.update_contact", "Propose changes to an existing contact (requires organizer approval).", "crm", UpdateContactInput, proposal_only("Updating a contact")),
        AgentTool("crm.log_interaction", "Propose recording a call, meeting, or conversation against a contact (requires organizer approval).", "crm", LogInteractionInput, proposal_only("Logging an interaction")),
        AgentTool("crm.create_deal", "Propose a new sales opportunity/deal (requires organizer approval).", "crm", CreateDealInput, proposal_only("Creating a deal")),
        AgentTool("crm.update_deal_stage", "Propose moving a deal to a new pipeline stage (requires organizer approval).", "crm", UpdateDealStageInput, proposal_only("Moving a deal")),
        AgentTool("crm.list_contacts", "Search the organization's real Noltra contacts/customers. Read-only.", "crm", ListContactsInput, list_contacts, read_only=True),
        AgentTool("crm.get_contact", "Load one Noltra contact's workspace: profile, CRM summary, open tasks, upcoming meetings, recent calls, health, notes. Read-only.", "crm", GetContactInput, get_contact, read_only=True),
        AgentTool("crm.list_deals", "List deals from the organization's connected CRM (HubSpot/Salesforce). Read-only.", "crm", ListDealsInput, list_deals, read_only=True),
    ]
