from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .backend import proposal_only
from .base import AgentTool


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


def build_tools() -> list[AgentTool]:
    return [
        AgentTool("email.draft_message", "Propose an email draft (requires organizer approval; nothing is saved or sent).", "email", DraftMessageInput, proposal_only("Saving an email draft")),
        AgentTool(
            "email.send_message",
            "Propose sending an email to a customer or contact (requires organizer approval; never sent directly).",
            "email",
            SendMessageInput,
            proposal_only("Sending an email"),
        ),
    ]
