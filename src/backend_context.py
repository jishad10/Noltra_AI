"""Read-only customer and calendar context from Main Backend.

Client for the service-to-service routes in "AI Backend Customer and Calendar
Context API":

    GET /api/v1/ai-internal/organizations/{organizationId}/customers
    GET /api/v1/ai-internal/organizations/{organizationId}/customers/{customerId}
    GET /api/v1/ai-internal/organizations/{organizationId}/calendar/events
    GET /api/v1/ai-internal/organizations/{organizationId}/calendar/availability

Every call carries the shared service secret and the `requesterUserId` that Main
Backend supplied for the current turn - never an id produced by the model.
Limits and ranges are clamped to the documented bounds here, so a caller cannot
ask for an unbounded page or calendar history.

Response bodies are tenant-private: they are returned to the caller but never
logged. Failures raise `BackendContextError`, carrying the HTTP status only.

Small parsers at the bottom turn the documented response outlines into the
compact shapes the chat turn needs (customer candidates, free slots, busy
intervals). They are deliberately tolerant about field names the outline leaves
open, and drop anything they cannot parse rather than guess.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from .action_payloads import is_email, parse_instant
from .config import settings

logger = logging.getLogger(__name__)

_PREFIX = "/api/v1/ai-internal/organizations"
_MONGO_ID = re.compile(r"[a-fA-F0-9]{24}")


class BackendContextError(Exception):
    """A lookup failed. `status` is the HTTP status, or None for a transport error."""

    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(message)
        self.status = status


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def utc_iso(instant: datetime) -> str:
    return instant.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class BackendContextClient:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        secret: str | None = None,
        timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = (base_url or settings.backend_api_url).rstrip("/")
        self._secret = secret if secret is not None else settings.ai_actions_shared_secret
        self._timeout = timeout if timeout is not None else settings.chat_context_timeout_seconds
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self._secret)

    async def _get(self, organization_id: str, path: str, requester_user_id: str | None, params: dict[str, Any]) -> dict[str, Any]:
        """`requester_user_id=None` only for a route that rejects it (CRM records)."""
        if not self._secret:
            raise BackendContextError(None, "The AI service secret is not configured.")
        url = f"{self._base_url}{_PREFIX}/{quote(organization_id, safe='')}{path}"
        query = {key: value for key, value in {"requesterUserId": requester_user_id, **params}.items() if value is not None}
        headers = {"Accept": "application/json", "x-ai-actions-secret": self._secret}
        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
                response = await client.get(url, params=query, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Main Backend context lookup unreachable: path=%s error=%s", path.split("/")[1], type(exc).__name__)
            raise BackendContextError(None, "Main Backend could not be reached.") from exc
        if response.status_code >= 400:
            logger.warning("Main Backend context lookup failed: path=%s status=%s", path.split("/")[1], response.status_code)
            raise BackendContextError(response.status_code, f"Main Backend lookup failed ({response.status_code}).")
        try:
            body = response.json()
        except ValueError as exc:
            raise BackendContextError(response.status_code, "Main Backend returned a non-JSON body.") from exc
        # The internal routes return raw JSON; tolerate the public envelope anyway.
        if isinstance(body, dict) and isinstance(body.get("data"), dict) and "success" in body:
            body = body["data"]
        if not isinstance(body, dict):
            raise BackendContextError(response.status_code, "Main Backend returned an unexpected body.")
        return body

    async def search_knowledge(
        self,
        organization_id: str,
        requester_user_id: str,
        embedding: list[float],
        embedding_model: str,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Rank the organization's knowledge-base chunks against `embedding`
        (cosine similarity, done by Main Backend over the vectors it stores)."""
        if not self._secret:
            raise BackendContextError(None, "The AI service secret is not configured.")
        url = f"{self._base_url}{_PREFIX}/{quote(organization_id, safe='')}/knowledge/search"
        headers = {"Accept": "application/json", "Content-Type": "application/json", "x-ai-actions-secret": self._secret}
        body = {"requesterUserId": requester_user_id, "embedding": embedding, "embeddingModel": embedding_model, "limit": _clamp(limit, 1, 20)}
        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
                response = await client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Main Backend knowledge search unreachable: error=%s", type(exc).__name__)
            raise BackendContextError(None, "Main Backend could not be reached.") from exc
        if response.status_code >= 400:
            logger.warning("Main Backend knowledge search failed: status=%s", response.status_code)
            raise BackendContextError(response.status_code, f"Main Backend lookup failed ({response.status_code}).")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BackendContextError(response.status_code, "Main Backend returned a non-JSON body.") from exc
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict) and "success" in payload:
            payload = payload["data"]
        return payload if isinstance(payload, dict) else {}

    async def user_get(self, path: str, access_token: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """One of Main Backend's organizer-facing routes (`path` starts with
        `/api/v1/`), read as the organizer: Main Backend checks their access token,
        organization and role exactly as it does for the app. Used only for the
        read-only business-data lookups (chat_business.py). The token is never
        logged; the public `{success, data}` envelope is unwrapped."""
        url = f"{self._base_url}{path}"
        query = {key: value for key, value in (params or {}).items() if value is not None}
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        label = path.split("/")[3] if path.count("/") > 2 else path
        try:
            async with httpx.AsyncClient(timeout=settings.chat_business_timeout_seconds, transport=self._transport) as client:
                response = await client.get(url, params=query, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Main Backend business lookup unreachable: path=%s error=%s", label, type(exc).__name__)
            raise BackendContextError(None, "Main Backend could not be reached.") from exc
        if response.status_code >= 400:
            logger.warning("Main Backend business lookup failed: path=%s status=%s", label, response.status_code)
            raise BackendContextError(response.status_code, f"Main Backend lookup failed ({response.status_code}).")
        try:
            body = response.json()
        except ValueError as exc:
            raise BackendContextError(response.status_code, "Main Backend returned a non-JSON body.") from exc
        if isinstance(body, dict) and "success" in body and "data" in body:
            body = body["data"]
        if not isinstance(body, dict):
            raise BackendContextError(response.status_code, "Main Backend returned an unexpected body.")
        return body

    async def search_customers(
        self,
        organization_id: str,
        requester_user_id: str,
        search: str,
        *,
        limit: int = 10,
        page: int = 1,
        status: str | None = None,
        lead_status: str | None = None,
    ) -> dict[str, Any]:
        return await self._get(organization_id, "/customers", requester_user_id, {
            "search": search.strip()[:200],
            "status": status,
            "leadStatus": lead_status,
            "page": max(1, int(page)),
            "limit": _clamp(limit, 1, 100),
        })

    async def recall_business_memory(
        self,
        organization_id: str,
        requester_user_id: str,
        *,
        contact_ids: list[str] | None = None,
        search: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Owner-approved (ACTIVE) business memories relevant to one turn."""
        ids = [i for i in dict.fromkeys(contact_ids or []) if _MONGO_ID.fullmatch(i)][:10]
        return await self._get(organization_id, "/business-memory", requester_user_id, {
            "contactIds": ",".join(ids) or None,
            "search": (search or "").strip()[:300] or None,
            "limit": _clamp(limit, 1, 50),
        })

    async def get_customer(
        self,
        organization_id: str,
        requester_user_id: str,
        customer_id: str,
        *,
        task_limit: int = 5,
        meeting_limit: int = 5,
        call_limit: int = 5,
        note_limit: int = 3,
        file_limit: int = 5,
    ) -> dict[str, Any]:
        return await self._get(organization_id, f"/customers/{quote(customer_id, safe='')}", requester_user_id, {
            "taskLimit": _clamp(task_limit, 1, 20),
            "meetingLimit": _clamp(meeting_limit, 1, 20),
            "callLimit": _clamp(call_limit, 1, 20),
            "noteLimit": _clamp(note_limit, 1, 20),
            "fileLimit": _clamp(file_limit, 1, 20),
        })

    async def list_calendar_events(
        self,
        organization_id: str,
        requester_user_id: str,
        start: datetime,
        end: datetime,
        *,
        limit: int = 50,
        page: int = 1,
    ) -> dict[str, Any]:
        if start >= end:
            raise BackendContextError(None, "The calendar range is empty.")
        return await self._get(organization_id, "/calendar/events", requester_user_id, {
            "from": utc_iso(start),
            "to": utc_iso(end),
            "page": max(1, int(page)),
            "limit": _clamp(limit, 1, 100),
        })

    async def get_availability(
        self,
        organization_id: str,
        requester_user_id: str,
        start: datetime,
        end: datetime,
        timezone_name: str,
        *,
        duration_minutes: int = 30,
        buffer_minutes: int | None = None,
        suggestion_limit: int | None = None,
        conflict_limit: int = 20,
    ) -> dict[str, Any]:
        if start >= end:
            raise BackendContextError(None, "The availability range is empty.")
        return await self._get(organization_id, "/calendar/availability", requester_user_id, {
            "from": utc_iso(start),
            "to": utc_iso(end),
            "timezone": timezone_name,
            "suggestionDurationMinutes": _clamp(duration_minutes, 15, 240),
            "bufferMinutes": max(0, settings.chat_availability_buffer_minutes if buffer_minutes is None else buffer_minutes),
            "suggestionLimit": _clamp(settings.chat_availability_suggestion_limit if suggestion_limit is None else suggestion_limit, 1, 20),
            "conflictLimit": _clamp(conflict_limit, 1, 100),
        })


    # -- Connected CRM (HubSpot / Salesforce) --------------------------------

    async def crm_objects(self, organization_id: str, requester_user_id: str, provider: str) -> dict[str, Any]:
        return await self._get(organization_id, f"/crm/{quote(provider, safe='')}/objects", requester_user_id, {})

    async def crm_schema(self, organization_id: str, requester_user_id: str, provider: str, object_type: str) -> dict[str, Any]:
        path = f"/crm/{quote(provider, safe='')}/objects/{quote(object_type, safe='')}/schema"
        return await self._get(organization_id, path, requester_user_id, {})

    async def crm_records(
        self,
        organization_id: str,
        provider: str,
        object_type: str,
        *,
        page: int = 1,
        limit: int = 20,
        external_id: str | None = None,
    ) -> dict[str, Any]:
        # Main Backend's records route is organization-scoped and rejects requesterUserId.
        path = f"/crm/{quote(provider, safe='')}/objects/{quote(object_type, safe='')}/records"
        return await self._get(organization_id, path, None, {
            "page": max(1, int(page)),
            "limit": _clamp(limit, 1, 100),
            "externalId": external_id,
        })


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CustomerCandidate:
    id: str
    name: str
    email: str | None = None
    company: str | None = None
    job_title: str | None = None

    def describe(self) -> str:
        """`Sarah Johnson (Operations Director, Acme Ltd., sarah@acme.com)`."""
        details = [d for d in (self.job_title, self.company, self.email) if d]
        return f"{self.name} ({', '.join(details)})" if details else self.name

    def as_fact(self) -> dict[str, Any]:
        fact = {"id": self.id, "name": self.name, "email": self.email, "company": self.company, "jobTitle": self.job_title}
        return {key: value for key, value in fact.items() if value}


def _text(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return " ".join(value.split())[:limit]


def parse_customers(body: dict[str, Any]) -> tuple[list[CustomerCandidate], int]:
    """Candidates with an id and a name, plus the total match count."""
    items = body.get("items") if isinstance(body.get("items"), list) else []
    candidates: list[CustomerCandidate] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        id, name = _text(item.get("id") or item.get("_id") or item.get("contactId"), 100), _text(item.get("name"))
        if not id or not name:
            continue
        email = item.get("email").strip().lower() if is_email(item.get("email")) else None
        candidates.append(CustomerCandidate(id, name, email, _text(item.get("company")), _text(item.get("jobTitle"))))
    pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
    total = pagination.get("total")
    return candidates, total if isinstance(total, int) and total >= len(candidates) else len(candidates)


def _instant(item: dict[str, Any], keys: tuple[str, ...]) -> datetime | None:
    for key in keys:
        value = item.get(key)
        if isinstance(value, dict):  # Google-style {"dateTime": ...}
            value = value.get("dateTime")
        if (instant := parse_instant(value)) is not None:
            return instant
    return None


_START_KEYS = ("startsAt", "startTime", "start", "startAt", "from")
_END_KEYS = ("endsAt", "endTime", "end", "endAt", "to")


def parse_suggestions(body: dict[str, Any]) -> list[tuple[datetime, datetime | None]] | None:
    """Free slots in the order Main Backend returned them, or None when Main
    Backend reports availability as not available (UNAVAILABLE is not "no slots")."""
    availability = body.get("availability") if isinstance(body.get("availability"), dict) else {}
    data = body.get("dataAvailability") if isinstance(body.get("dataAvailability"), dict) else {}
    if availability.get("availability") != "AVAILABLE" or data.get("availability", "AVAILABLE") != "AVAILABLE":
        return None
    slots: list[tuple[datetime, datetime | None]] = []
    for item in availability.get("suggestions") or []:
        if isinstance(item, dict) and (start := _instant(item, _START_KEYS)) is not None:
            slots.append((start, _instant(item, _END_KEYS)))
    return slots


@dataclass(frozen=True)
class BusyEvent:
    start: datetime
    end: datetime
    title: str | None


def parse_events(body: dict[str, Any]) -> list[BusyEvent]:
    """Events with a parseable start and end; cancelled or failed events are skipped."""
    items = next((body[key] for key in ("items", "events", "data") if isinstance(body.get(key), list)), [])
    events: list[BusyEvent] = []
    for item in items:
        if not isinstance(item, dict) or str(item.get("status") or "").upper() in ("CANCELLED", "CANCELED", "FAILED"):
            continue
        start, end = _instant(item, _START_KEYS), _instant(item, _END_KEYS)
        if start is not None and end is not None and end > start:
            events.append(BusyEvent(start, end, _text(item.get("title") or item.get("summary"), 120)))
    return events
