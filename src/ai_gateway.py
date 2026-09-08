"""Small, deliberately narrow client for the backend's internal AI gateway.

The AI process only reads context and submits results/proposals through this
client.  It never uses a user JWT and it has no methods for Tasks, Meetings,
Calendar events, CRM mutations, or email delivery.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import settings


class AIGatewayError(RuntimeError):
    """A safe error suitable for exposing as a 502 to the calling backend."""


class BackendAIGateway:
    def _headers(self, organization_id: str | None = None) -> dict[str, str]:
        if not settings.ai_actions_shared_secret:
            raise AIGatewayError("AI_ACTIONS_SHARED_SECRET is not configured.")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "x-ai-actions-secret": settings.ai_actions_shared_secret,
        }
        if organization_id:
            headers["x-organization-id"] = organization_id
        return headers

    @staticmethod
    def _unwrap(response: httpx.Response) -> Any:
        try:
            payload = response.json()
        except ValueError:
            payload = {"message": response.text}
        if response.is_error:
            detail = payload.get("message") or payload.get("error") if isinstance(payload, dict) else payload
            raise AIGatewayError(str(detail or f"Backend AI gateway returned {response.status_code}."))
        # The existing backend convention is { success, data }; accepting a raw
        # body keeps this client compatible with the internal module as it ships.
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    async def _request(
        self,
        method: str,
        path: str,
        *,
        organization_id: str | None = None,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{settings.backend_api_url.rstrip('/')}{path}"
        try:
            async with httpx.AsyncClient(timeout=settings.ai_service_timeout_seconds) as client:
                response = await client.request(
                    method,
                    url,
                    headers=self._headers(organization_id),
                    params={key: value for key, value in (params or {}).items() if value is not None},
                    json=body,
                )
        except httpx.RequestError as exc:
            raise AIGatewayError("Could not reach the backend AI gateway.") from exc
        return self._unwrap(response)

    async def source_context(self, organization_id: str, source_type: str, source_id: str) -> dict[str, Any]:
        data = await self._request(
            "GET",
            f"/internal/ai/sources/{source_type}/{source_id}/context",
            organization_id=organization_id,
        )
        if not isinstance(data, dict):
            raise AIGatewayError("Backend returned an invalid source context.")
        return data

    async def organization_context(self, organization_id: str) -> dict[str, Any]:
        data = await self._request("GET", f"/internal/ai/organizations/{organization_id}/context", organization_id=organization_id)
        if not isinstance(data, dict):
            raise AIGatewayError("Backend returned an invalid organization context.")
        return data

    async def submit_proposal(self, organization_id: str, proposal: dict[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/api/v1/ai-actions/proposals", organization_id=organization_id, body=proposal)
        return data if isinstance(data, dict) else {"result": data}

    async def report_job_event(self, organization_id: str, job_id: str, event: dict[str, Any]) -> dict[str, Any]:
        data = await self._request(
            "POST",
            f"/internal/ai/jobs/{job_id}/events",
            organization_id=organization_id,
            body={"jobId": job_id, **event},
        )
        return data if isinstance(data, dict) else {"result": data}

    async def heartbeat(self, organization_id: str, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", f"/internal/ai/agents/{agent_id}/heartbeat", organization_id=organization_id, body=payload)
        return data if isinstance(data, dict) else {"result": data}
