"""Older conversation history for AI chat turns (chat contract §9).

Main Backend pushes the most recent messages with every turn. When it says older
messages exist and the model decides it genuinely needs them, this fetches one
bounded page from the supplied `olderMessagesPath` with the service secret.

The path is only followed when it is the internal messages route for the
request's own organization and conversation, so a tampered path can never read
another tenant or a public user-JWT route. A response naming a different
conversation or organization is discarded. Nothing fetched is persisted; any
failure just means the turn is answered from the pushed history.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

from .config import settings

logger = logging.getLogger(__name__)

SENDER_TYPES = frozenset({"USER", "AI", "SYSTEM"})


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def expected_history_path(organization_id: str, conversation_id: str) -> str:
    return (
        f"/api/v1/ai-internal/organizations/{quote(organization_id, safe='')}"
        f"/conversations/{quote(conversation_id, safe='')}/messages"
    )


def _clean_items(items: Any, limit: int) -> list[dict[str, Any]]:
    """Well-formed messages only, in chronological order (oldest first)."""
    cleaned: list[tuple[datetime, dict[str, Any]]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        created_at = _instant(item.get("createdAt"))
        if (
            created_at is None
            or not isinstance(item.get("id"), str)
            or item.get("senderType") not in SENDER_TYPES
            or not isinstance(item.get("content"), str)
        ):
            continue
        cleaned.append((created_at, {
            "id": item["id"],
            "senderType": item["senderType"],
            "content": item["content"][:20_000],
            "createdAt": item["createdAt"],
        }))
    cleaned.sort(key=lambda pair: pair[0])  # stable: equal timestamps keep page order
    return [message for _, message in cleaned][-limit:]


async def fetch_older_messages(request: dict[str, Any]) -> list[dict[str, Any]]:
    """One page of older messages for this turn, or `[]` when none are available."""
    page = request["historyPage"]
    path = page.get("olderMessagesPath")
    secret = settings.ai_actions_shared_secret
    if not page.get("hasOlder") or not path or not secret:
        return []

    organization_id, conversation_id = request["organizationId"], request["conversation"]["id"]
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.path != expected_history_path(organization_id, conversation_id):
        logger.warning("Ignoring olderMessagesPath outside this conversation: turnId=%s", request["turnId"])
        return []

    limit = max(1, settings.chat_history_page_limit)
    params = dict(parse_qsl(parsed.query))
    try:
        params["limit"] = str(min(int(params.get("limit", limit)), limit))
    except ValueError:
        params["limit"] = str(limit)
    if page.get("olderMessagesCursor") and "cursor" not in params:
        params["cursor"] = page["olderMessagesCursor"]

    url = f"{settings.backend_api_url.rstrip('/')}{parsed.path}"
    try:
        async with httpx.AsyncClient(timeout=settings.chat_history_timeout_seconds) as client:
            response = await client.get(url, params=params, headers={"Accept": "application/json", "x-ai-actions-secret": secret})
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Older chat history unavailable: turnId=%s error=%s", request["turnId"], type(exc).__name__)
        return []

    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        body = body["data"]
    if not isinstance(body, dict):
        return []
    conversation = body.get("conversation")
    if isinstance(conversation, dict) and (
        conversation.get("id") not in (None, conversation_id)
        or conversation.get("organizationId") not in (None, organization_id)
    ):
        logger.warning("Discarding older chat history for a different conversation: turnId=%s", request["turnId"])
        return []
    return _clean_items(body.get("items"), int(params["limit"]))
