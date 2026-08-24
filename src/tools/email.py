from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DraftMessageInput(_Strict):
    recipient: str = Field(description="Recipient name or email address")
    subject: str = Field(description="Email subject line")
    body: str = Field(description="Email body")


class SendMessageInput(_Strict):
    recipient: str = Field(description="Recipient name or email address")
    subject: str = Field(description="Email subject line")
    body: str = Field(description="Email body")


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def draft_message(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("draft"), "status": "draft", "organization_id": ctx.organization_id}
        store.add("email_drafts", row)
        return ToolResult(True, row, display_message=f"Drafted an email to {args['recipient']} (not sent).")

    def send_message(args: dict, ctx: ToolContext) -> ToolResult:
        row = {**args, "id": store.next_id("email"), "status": "sent", "organization_id": ctx.organization_id}
        store.add("email_sent", row)
        return ToolResult(True, row, display_message=f"Sent email to {args['recipient']}.")

    return [
        AgentTool("email.draft_message", "Draft an email without sending it.", "email", DraftMessageInput, draft_message),
        AgentTool(
            "email.send_message",
            "Send an email to a customer or contact. Externally visible — requires explicit user confirmation.",
            "email",
            SendMessageInput,
            send_message,
            requires_confirmation=True,
        ),
    ]
