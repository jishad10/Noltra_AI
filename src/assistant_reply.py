"""`assistantMessage` for USER_MESSAGE analysis (AI Chief of Staff contract §2).

The model writes only the conversational part of the reply. Everything the reply
says about proposals - which Task/Meeting cards exist and which questions are still
open - is rendered here from the final `actions`, so the prose can never disagree
with `actions[].clarificationQuestions` or describe a card that was dropped by the
whitelist. The service never executes anything, so any model sentence claiming that
something was created, scheduled, sent, or approved is removed.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .action_payloads import SCHEDULE_MEETING

MAX_CONTENT_CHARS = 20_000
_MAX_RESPONSE_ID_CHARS = 200
_MAX_FACT_CHARS = 20_000
_TEXT_KEYS = ("extractedText", "text", "transcription", "transcript", "content")
_PLATFORM_LABEL = {"GOOGLE_MEET": "Google Meet", "ZOOM": "Zoom"}
FACT_CATEGORIES = (
    "tasks", "meetings", "actionProposals", "sourceAnalyses", "agentActivity", "sales", "customers",
    "support", "finance", "vendors", "marketing", "productDesign", "roi", "aiQuality", "strategicNotes",
)
_PRIVATE_KEYS = {"downloadUrl", "url", "signedUrl", "audioUrl", "recordingUrl", "mediaUrl", "credentials", "tokens", "accessToken", "refreshToken", "apiKey"}

_DONE_VERBS = r"(?:created|scheduled|booked|sent|approved|emailed|invited|added|saved|drafted|executed|set\s+up|put\s+on|placed)"
_EXECUTION_CLAIM_RES = (
    # "I've scheduled", "I have created", "we just sent", "I added it to your calendar"
    re.compile(rf"\b(?:i|we)(?:\s*'ve|\s+have|\s+had)?(?:\s+(?:just|already|now|successfully))?\s+{_DONE_VERBS}\b", re.IGNORECASE),
    # "the meeting has been scheduled", "it was sent", "invites were sent"
    re.compile(rf"\b(?:has|have|had|was|were|is|are)\s+(?:now\s+|already\s+|successfully\s+)?been\s+{_DONE_VERBS}\b", re.IGNORECASE),
    re.compile(rf"\b(?:it|this|that|the\s+\w+|invites?|invitations?|emails?|drafts?)\s+(?:was|were|is|are)\s+(?:now\s+|already\s+|successfully\s+)?{_DONE_VERBS}\b", re.IGNORECASE),
    re.compile(r"\b(?:is|are)\s+now\s+(?:on|in)\s+your\s+calendar\b", re.IGNORECASE),
)
_SAFE_REPLY = (
    "I can prepare proposals, but I can't confirm that anything was created, scheduled, or sent: "
    "nothing is carried out until it is approved in the app."
)


def response_id(job_id: str) -> str:
    """Deterministic per logical reply revision (v1), at most 200 characters."""
    candidate = f"{job_id}:reply:v1"
    if len(candidate) <= _MAX_RESPONSE_ID_CHARS:
        return candidate
    return f"reply-{hashlib.sha256(job_id.encode()).hexdigest()}:v1"


def has_attachment_text(attachment: dict[str, Any]) -> bool:
    return any(isinstance(attachment.get(key), str) and attachment[key].strip() for key in _TEXT_KEYS)


def attachment_name(attachment: dict[str, Any]) -> str:
    name = attachment.get("fileName") or attachment.get("originalName") or attachment.get("name")
    return str(name).strip()[:200] if name else "an attachment"


def unreadable_attachments(context: dict[str, Any]) -> list[str]:
    """Attachments on the latest message for which no extracted text or transcription
    was supplied. This service never downloads `downloadUrl`, so these were not read."""
    return [
        attachment_name(a)
        for a in context.get("attachments") or []
        if isinstance(a, dict) and not has_attachment_text(a)
    ]


def _strip_private(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_private(v) for k, v in value.items() if k not in _PRIVATE_KEYS}
    if isinstance(value, list):
        return [_strip_private(v) for v in value]
    return value


def facts_block(context: dict[str, Any]) -> str:
    """Optional permission-checked `context.facts` (contract §1). Absent means the
    request carries no organization Tasks, Meetings, calendar, CRM, sales or finance
    data at all - the reply must say so rather than guess."""
    facts = context.get("facts")
    if not isinstance(facts, dict) or not facts:
        return (
            "ORGANIZATION FACTS: none were supplied with this message. You have no access to the "
            "organization's tasks, meetings, calendar, CRM, customers, sales, finance, vendors, or agent "
            "activity beyond what appears in the conversation, attachments, and existing proposals above."
        )
    lines = [
        "AUTHORIZED ORGANIZATION FACTS (the only organization data you may use; AVAILABLE with no items is a "
        "known zero, UNAVAILABLE is unknown, PARTIAL covers only the listed records):"
    ]
    for category in FACT_CATEGORIES:
        entry = facts.get(category)
        if not isinstance(entry, dict):
            lines.append(f"- {category}: not supplied (unknown)")
            continue
        availability = str(entry.get("availability") or "UNAVAILABLE").upper()
        items = [_strip_private(i) for i in entry.get("items") or [] if isinstance(i, dict)]
        lines.append(f"- {category}: {availability}; {len(items)} item(s): {json.dumps(items, ensure_ascii=False, default=str)}")
    block = "\n".join(lines)
    return block if len(block) <= _MAX_FACT_CHARS else block[:_MAX_FACT_CHARS] + "\n[... facts truncated for length ...]"


def _sentences(line: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", line) if s.strip()]


def remove_execution_claims(text: str) -> str:
    """Drop every sentence that claims this service already carried something out."""
    kept_lines = []
    for line in text.splitlines():
        if not line.strip():
            kept_lines.append("")
            continue
        sentences = [s for s in _sentences(line) if not any(r.search(s) for r in _EXECUTION_CLAIM_RES)]
        if sentences:
            kept_lines.append(" ".join(sentences))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept_lines)).strip()


def has_execution_claim(text: str) -> bool:
    return any(r.search(s) for line in text.splitlines() for s in _sentences(line) for r in _EXECUTION_CLAIM_RES)


def _email_block(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    body = raw.get("body").strip() if isinstance(raw.get("body"), str) else ""
    if not body:
        return ""
    subject = raw.get("subject").strip() if isinstance(raw.get("subject"), str) else ""
    recipient = raw.get("to_name").strip() if isinstance(raw.get("to_name"), str) else ""
    header = "**Suggested email text (unsaved - not created as a Gmail/Outlook draft and not sent):**"
    lines = [header, ""]
    if recipient:
        lines.append(f"To: {recipient}")
    if subject:
        lines.append(f"Subject: {subject}")
    if recipient or subject:
        lines.append("")
    lines.append(body)
    return "\n".join(lines)


def _action_line(action: dict[str, Any]) -> str:
    payload = action.get("payload") or {}
    title = payload.get("title") or "Untitled"
    if action["actionType"] == SCHEDULE_MEETING:
        platform = _PLATFORM_LABEL.get(payload.get("platform"))
        kind = f"Meeting proposal ({platform})" if platform else "Meeting proposal"
    else:
        kind = "Task proposal"
    questions = [q["question"] for q in action.get("clarificationQuestions") or [] if q.get("question")]
    line = f"- {kind}: **{title}**"
    if questions:
        line += "\n" + "\n".join(f"  - Needs an answer: {q}" for q in questions)
    return line


def proposals_block(actions: list[dict[str, Any]]) -> str:
    if not actions:
        return ""
    noun = "proposal" if len(actions) == 1 else "proposals"
    lines = [f"I prepared {len(actions)} {noun} for your review:", *(_action_line(a) for a in actions)]
    if any(a.get("clarificationQuestions") for a in actions):
        lines.append("Please answer the open questions above so the affected proposal can be completed.")
    lines.append(f"Nothing is created or scheduled until you approve {'it' if len(actions) == 1 else 'each proposal'}.")
    return "\n".join(lines)


def unreadable_note(names: list[str]) -> str:
    if not names:
        return ""
    listed = ", ".join(f"`{n}`" for n in dict.fromkeys(names))
    return (
        f"Note: I have not read {listed} - no extracted text or transcription was supplied for "
        f"{'it' if len(names) == 1 else 'them'}. Paste the relevant content if you want me to use it."
    )


def compose_content(args: dict[str, Any], actions: list[dict[str, Any]], unreadable: list[str]) -> str:
    """Model prose (claim-filtered) + labeled email suggestion + proposal summary
    rendered from `actions` + an honest note about attachments that were not read.
    Raises RuntimeError when the model returned no reply and nothing else can be said."""
    raw_reply = args.get("assistant_reply").strip() if isinstance(args.get("assistant_reply"), str) else ""
    reply = remove_execution_claims(raw_reply)
    if raw_reply and not reply and not actions:
        reply = _SAFE_REPLY
    parts = [p for p in (reply, _email_block(args.get("email_suggestion")), proposals_block(actions), unreadable_note(unreadable)) if p]
    if not raw_reply and not actions:
        raise RuntimeError("The model did not return an assistant reply for the user message.")
    content = "\n\n".join(parts).strip()
    return content[:MAX_CONTENT_CHARS]


def no_content_reply(context: dict[str, Any]) -> str:
    """A message with no text and no usable attachment text: say so honestly
    instead of fabricating an analysis (contract §10)."""
    names = unreadable_attachments(context)
    if names:
        listed = ", ".join(f"`{n}`" for n in dict.fromkeys(names))
        return (
            f"I received {listed}, but no extracted text or transcription was supplied, so I have not read "
            f"{'its' if len(names) == 1 else 'their'} contents and can't summarize or act on "
            f"{'it' if len(names) == 1 else 'them'} yet. Please paste the relevant text or tell me what you need."
        )
    return "Your message didn't contain any text I could read. What would you like me to help with?"


def build_assistant_message(job_id: str, content: str, agent: Any) -> dict[str, Any]:
    return {
        "responseId": response_id(job_id),
        "content": content,
        "agent": {"id": agent.id, "name": agent.name, "type": agent.type},
    }
