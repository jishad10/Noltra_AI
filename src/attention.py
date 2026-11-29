"""Laura's "what needs your attention" assessment (`POST /api/v1/ai/attention/assess`).

Main Backend's proactive monitor finds the signals deterministically (overdue
tasks, open follow-ups, stalled proposals and deals, waiting approvals, open
tickets, upcoming meetings) and sends them here. The model only ranks them
(URGENT / IMPORTANT / CAN_WAIT), writes a short headline, why it matters and
the next step for each, and a one-paragraph opening summary.

Nothing here can introduce an item: every returned item must cite a supplied
signal id, and a signal the model skips or garbles keeps its supplied wording.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from .llm import LLMClient

logger = logging.getLogger(__name__)

TOOL_NAME = "submit_attention_report"
URGENCIES = ("URGENT", "IMPORTANT", "CAN_WAIT")
_MAX_ITEMS = 60
_MODEL_TIMEOUT_SECONDS = 20.0  # Main Backend waits 30 s, then uses its own rules


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return " ".join(value.split())[:limit]


def _fallback_item(signal: dict[str, Any]) -> dict[str, Any]:
    return {
        "signalId": signal["id"],
        "urgency": str(signal.get("urgency")).upper() if str(signal.get("urgency")).upper() in URGENCIES else "IMPORTANT",
        "headline": _text(signal.get("title"), 200) or "Needs attention",
        "why": _text(signal.get("detail"), 600) or "",
        "recommendedAction": _text(signal.get("recommendedAction"), 400) or "Review it.",
    }


def fallback_summary(items: list[dict[str, Any]], name: str | None) -> str:
    urgent = sum(1 for i in items if i["urgency"] == "URGENT")
    important = sum(1 for i in items if i["urgency"] == "IMPORTANT")
    greeting = f"Good morning{', ' + name if name else ''}."
    if not urgent and not important:
        return f"{greeting} Nothing urgent today; {len(items)} item{'s' if len(items) != 1 else ''} can wait."
    pressing = urgent + important
    return f"{greeting} {pressing} thing{'s' if pressing != 1 else ''} need{'s' if pressing == 1 else ''} your attention today: {urgent} urgent and {important} important."


def tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": "Submit the ranked attention report. Call exactly once.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "2-3 sentences addressed to the owner, opening like a chief of staff's morning update: how many things need attention, the most important one or two by name, and what can wait.",
                    },
                    "items": {
                        "type": "array",
                        "description": "One entry per supplied signal worth listing, most pressing first.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "signalId": {"type": "string", "description": "The id of the supplied signal, copied exactly."},
                                "urgency": {"type": "string", "enum": list(URGENCIES)},
                                "headline": {"type": "string", "description": "Max 120 characters, names the customer/task/deal."},
                                "why": {"type": "string", "description": "One or two sentences: why it matters now, using only the signal's facts."},
                                "recommendedAction": {"type": "string", "description": "The single concrete next step, imperative mood."},
                            },
                            "required": ["signalId", "urgency", "headline", "why", "recommendedAction"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["summary", "items"],
                "additionalProperties": False,
            },
        },
    }


SYSTEM_PROMPT = """You are Laura, the AI Chief of Staff of a small business. Each morning (and whenever
the owner asks "what needs my attention?") you review the signals Noltra found in the
business data and tell the owner what needs attention, in order.

RANKING
- URGENT: money, a customer relationship or a commitment is at real risk today (a
  deal past its close date, an urgent customer ticket, a promise to a customer that is
  a week late, high-priority work that is overdue).
- IMPORTANT: should be handled today or tomorrow, but nothing breaks this morning.
- CAN_WAIT: worth knowing, no action needed today (upcoming meetings, fresh approvals).
- You may move a signal up or down one level when its facts justify it; say why.

WRITING
- headline names the specific customer, task or deal. why uses only the facts given -
  never invent amounts, names, dates or causes. recommendedAction is one concrete step.
- Group nothing away: return one entry per signal you list, copying its id exactly.
- summary: 2-3 sentences addressed to the owner by first name if given, like a chief
  of staff's morning update. No bullet points in the summary.

Call `submit_attention_report` exactly once."""


def validate_report(args: dict[str, Any], signals: list[dict[str, Any]], name: str | None) -> dict[str, Any]:
    by_id = {s["id"]: s for s in signals}
    items: list[dict[str, Any]] = []
    used: set[str] = set()
    for raw in args.get("items") if isinstance(args.get("items"), list) else []:
        signal_id = raw.get("signalId") if isinstance(raw, dict) else None
        if not isinstance(signal_id, str) or signal_id not in by_id or signal_id in used:
            continue
        fallback = _fallback_item(by_id[raw["signalId"]])
        used.add(raw["signalId"])
        items.append(
            {
                "signalId": raw["signalId"],
                "urgency": raw.get("urgency") if raw.get("urgency") in URGENCIES else fallback["urgency"],
                "headline": _text(raw.get("headline"), 200) or fallback["headline"],
                "why": _text(raw.get("why"), 600) or fallback["why"],
                "recommendedAction": _text(raw.get("recommendedAction"), 400) or fallback["recommendedAction"],
            }
        )
    items.extend(_fallback_item(s) for s in signals if s["id"] not in used)
    items.sort(key=lambda i: URGENCIES.index(i["urgency"]))
    summary = _text(args.get("summary"), 1_000) or fallback_summary(items, name)
    return {"summary": summary, "items": items}


async def assess_attention(request: dict[str, Any], llm_client: LLMClient | None) -> dict[str, Any]:
    """`request` is the validated body (camelCase). Returns `{summary, items}`."""
    signals = list({s["id"]: s for s in request.get("signals") or [] if isinstance(s, dict) and isinstance(s.get("id"), str)}.values())[:_MAX_ITEMS]
    name = _text((request.get("requester") or {}).get("name"), 100)
    if not signals:
        return {"summary": f"Good morning{', ' + name if name else ''}. Nothing needs your attention right now.", "items": []}
    if llm_client is None or not getattr(llm_client, "configured", True):
        return validate_report({}, signals, name)

    organization = request.get("organization") or {}
    header = [
        f"Now: {request.get('now')} (owner's timezone: {request.get('timezone') or 'unknown'})",
        f"Owner's first name: {name or 'unknown'}",
        f"Business: {json.dumps({k: v for k, v in organization.items() if v}, ensure_ascii=False)}",
        "SIGNALS (JSON):",
        json.dumps(signals, ensure_ascii=False, default=str),
    ]
    try:
        turn = await asyncio.wait_for(
            llm_client.complete(
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": "\n".join(header)}],
                tools=[tool_spec()],
                force_tool=TOOL_NAME,
            ),
            timeout=_MODEL_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # the backend falls back to its own rules on any failure
        logger.warning("Attention assessment model call failed: %s", type(exc).__name__)
        return validate_report({}, signals, name)
    args = turn.tool_calls[0].arguments if turn and turn.tool_calls and isinstance(turn.tool_calls[0].arguments, dict) else {}
    return validate_report(args, signals, name)
