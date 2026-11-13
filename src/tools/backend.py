"""Real Main Backend reads for agent tools.

Agent tools never keep their own copy of business data: every read goes to Main
Backend, the source of truth, and every write is a proposal the organizer must
approve there (see `proposal_only`).

- `user_get` calls a public route with the organizer's own access token, so Main
  Backend applies that user's permissions and organization scope.
- `internal_get` calls an `/ai-internal` route with the service secret and the
  authenticated user's id as `requesterUserId` - never an id from model output.

Response bodies are tenant-private and never logged.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import httpx

from src.config import settings

from ..types import ToolContext, ToolResult

logger = logging.getLogger(__name__)

_TIMEOUT = 20.0


def _unwrap(response: httpx.Response) -> Any:
    try:
        body = response.json()
    except ValueError:
        body = {"message": response.text[:200]}
    if response.status_code >= 400:
        detail = body.get("message") if isinstance(body, dict) else None
        if isinstance(detail, list):
            detail = "; ".join(str(d) for d in detail)
        raise ValueError(str(detail) if detail else f"Noltra returned an error ({response.status_code}).")
    if isinstance(body, dict) and "success" in body and "data" in body:
        return body["data"]
    return body


def _get(url: str, headers: dict[str, str], params: dict[str, Any], label: str) -> Any:
    clean = {key: value for key, value in params.items() if value is not None and value != ""}
    try:
        response = httpx.get(url, headers={"Accept": "application/json", **headers}, params=clean, timeout=_TIMEOUT)
    except httpx.RequestError as exc:
        logger.warning("Main Backend read failed: %s error=%s", label, type(exc).__name__)
        raise ValueError("Noltra could not be reached. Please try again.") from exc
    if response.status_code >= 400:
        logger.warning("Main Backend read failed: %s status=%s", label, response.status_code)
    return _unwrap(response)


def user_get(ctx: ToolContext, path: str, params: dict[str, Any] | None = None) -> Any:
    if not ctx.access_token:
        raise ValueError("No signed-in Noltra session for this request, so this data can't be read.")
    url = f"{settings.backend_api_url.rstrip('/')}{path}"
    return _get(url, {"Authorization": f"Bearer {ctx.access_token}"}, params or {}, path.split("/")[3] if path.count("/") > 2 else path)


def internal_get(ctx: ToolContext, path: str, params: dict[str, Any] | None = None) -> Any:
    secret = settings.ai_actions_shared_secret
    if not secret:
        raise ValueError("The AI service is not configured to read Noltra data.")
    url = f"{settings.backend_api_url.rstrip('/')}/api/v1/ai-internal/organizations/{quote(ctx.organization_id, safe='')}{path}"
    return _get(url, {"x-ai-actions-secret": secret}, {"requesterUserId": ctx.user_id, **(params or {})}, path.split("/")[1])


def proposal_only(action: str):
    """Execute function for a mutating tool. Nothing in the AI service writes
    business data: a task, contact, deal or email is only ever created by the
    organizer approving a proposal in Main Backend. Calling this never pretends
    to have succeeded."""

    def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult(
            False,
            error=f"{action} can't be done directly. Prepare it as a proposal for the organizer to approve in Noltra.",
        )

    return execute
