from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from src.config import settings

from ..types import ToolContext, ToolResult
from .base import AgentTool
from .store import MockDataStore


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _DateRangeInput(_Strict):
    date: str | None = Field(default=None, description="Single date filter, YYYY-MM-DD. Cannot be combined with from_date/to_date.")
    from_date: str | None = Field(default=None, description="Range start date, YYYY-MM-DD. Must be paired with to_date.")
    to_date: str | None = Field(default=None, description="Range end date, YYYY-MM-DD. Must be paired with from_date.")


class GetConnectionInput(_Strict):
    pass


class GetPagePostsInput(_DateRangeInput):
    page_id: str = Field(description="Connected Meta page id")
    limit: int | None = Field(default=None, description="Max number of results")


class GetPostCommentsInput(_DateRangeInput):
    page_id: str = Field(description="Connected Meta page id")
    post_id: str = Field(description="Post id to fetch comments for")
    limit: int | None = Field(default=None, description="Max number of results")


class GetPageMessagesInput(_DateRangeInput):
    page_id: str = Field(description="Connected Meta page id")
    start_time: str | None = Field(default=None, description="HH:mm or HH:mm:ss")
    end_time: str | None = Field(default=None, description="HH:mm or HH:mm:ss")
    timezone_offset: str | None = Field(default=None, description="'Z' or an offset like '+06:00'")
    limit: int | None = Field(default=None, description="Max number of results")


class GetPageInsightsInput(_DateRangeInput):
    page_id: str = Field(description="Connected Meta page id")
    metrics: str | None = Field(default=None, description="Comma-separated metric names")
    period: str | None = Field(default=None, description="e.g. 'day'")


class GetPageOverviewInput(_DateRangeInput):
    page_id: str = Field(description="Connected Meta page id")
    start_time: str | None = Field(default=None, description="HH:mm or HH:mm:ss")
    end_time: str | None = Field(default=None, description="HH:mm or HH:mm:ss")
    timezone_offset: str | None = Field(default=None, description="'Z' or an offset like '+06:00'")
    limit: int | None = Field(default=None, description="Max number of results")
    metrics: str | None = Field(default=None, description="Comma-separated metric names")
    period: str | None = Field(default=None, description="e.g. 'day'")


def _require_token(ctx: ToolContext) -> str:
    if not ctx.access_token:
        raise ValueError(
            "No authenticated Meta session for this request - the caller must send a valid "
            "Bearer token for Meta tools to work."
        )
    return ctx.access_token


def _check_date_params(args: dict[str, Any]) -> None:
    date, from_date, to_date = args.get("date"), args.get("from_date"), args.get("to_date")
    if date and (from_date or to_date):
        raise ValueError("Do not send 'date' together with 'from_date'/'to_date'.")
    if bool(from_date) != bool(to_date):
        raise ValueError("'from_date' and 'to_date' must be provided together.")


def _backend_get(path: str, token: str, params: dict[str, Any]) -> Any:
    """GET a path on the Meta-connected backend, forwarding the caller's own JWT. Never
    logs the token - only the response is surfaced, backend error bodies relayed as-is."""
    clean_params = {k: v for k, v in params.items() if v is not None}
    url = f"{settings.backend_api_url.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    try:
        response = httpx.get(url, headers=headers, params=clean_params, timeout=30.0)
    except httpx.RequestError as exc:
        raise ValueError("Could not reach the Meta backend.") from exc

    try:
        body = response.json()
    except ValueError:
        body = {"message": response.text}

    if response.status_code >= 400:
        detail = (body.get("message") or body.get("error")) if isinstance(body, dict) else body
        raise ValueError(str(detail) if detail else f"Backend request failed ({response.status_code}).")

    return body


def build_tools(store: MockDataStore) -> list[AgentTool]:
    def get_connection(args: dict, ctx: ToolContext) -> ToolResult:
        token = _require_token(ctx)
        data = _backend_get("/api/v1/meta/connection", token, {})
        pages = data.get("data", {}).get("metadata", {}).get("pages", []) if isinstance(data, dict) else []
        return ToolResult(True, data, display_message=f"Meta connection status retrieved ({len(pages)} connected page(s)).")

    def get_page_posts(args: dict, ctx: ToolContext) -> ToolResult:
        token = _require_token(ctx)
        _check_date_params(args)
        params = {"date": args.get("date"), "fromDate": args.get("from_date"), "toDate": args.get("to_date"), "limit": args.get("limit")}
        data = _backend_get(f"/api/v1/meta/pages/{args['page_id']}/posts", token, params)
        return ToolResult(True, data, display_message=f"Retrieved posts for page {args['page_id']}.")

    def get_post_comments(args: dict, ctx: ToolContext) -> ToolResult:
        token = _require_token(ctx)
        _check_date_params(args)
        params = {"date": args.get("date"), "fromDate": args.get("from_date"), "toDate": args.get("to_date"), "limit": args.get("limit")}
        data = _backend_get(f"/api/v1/meta/pages/{args['page_id']}/posts/{args['post_id']}/comments", token, params)
        return ToolResult(True, data, display_message=f"Retrieved comments for post {args['post_id']}.")

    def get_page_messages(args: dict, ctx: ToolContext) -> ToolResult:
        token = _require_token(ctx)
        _check_date_params(args)
        params = {
            "date": args.get("date"),
            "fromDate": args.get("from_date"),
            "toDate": args.get("to_date"),
            "startTime": args.get("start_time"),
            "endTime": args.get("end_time"),
            "timezoneOffset": args.get("timezone_offset"),
            "limit": args.get("limit"),
        }
        data = _backend_get(f"/api/v1/meta/pages/{args['page_id']}/messages", token, params)
        return ToolResult(True, data, display_message=f"Retrieved messages for page {args['page_id']}.")

    def get_page_insights(args: dict, ctx: ToolContext) -> ToolResult:
        token = _require_token(ctx)
        _check_date_params(args)
        params = {
            "date": args.get("date"),
            "fromDate": args.get("from_date"),
            "toDate": args.get("to_date"),
            "metrics": args.get("metrics"),
            "period": args.get("period"),
        }
        data = _backend_get(f"/api/v1/meta/pages/{args['page_id']}/insights", token, params)
        return ToolResult(True, data, display_message=f"Retrieved insights for page {args['page_id']}.")

    def get_page_overview(args: dict, ctx: ToolContext) -> ToolResult:
        token = _require_token(ctx)
        _check_date_params(args)
        params = {
            "date": args.get("date"),
            "fromDate": args.get("from_date"),
            "toDate": args.get("to_date"),
            "startTime": args.get("start_time"),
            "endTime": args.get("end_time"),
            "timezoneOffset": args.get("timezone_offset"),
            "limit": args.get("limit"),
            "metrics": args.get("metrics"),
            "period": args.get("period"),
        }
        data = _backend_get(f"/api/v1/meta/pages/{args['page_id']}/overview", token, params)
        return ToolResult(True, data, display_message=f"Retrieved overview for page {args['page_id']}.")

    return [
        AgentTool("meta.get_connection", "Get Meta (Facebook/Instagram) connection status and the list of connected pages. Read-only.", "meta", GetConnectionInput, get_connection, read_only=True),
        AgentTool("meta.get_page_posts", "Get posts for a connected Meta page. Read-only.", "meta", GetPagePostsInput, get_page_posts, read_only=True),
        AgentTool("meta.get_page_insights", "Get performance insights/metrics for a connected Meta page. Read-only.", "meta", GetPageInsightsInput, get_page_insights, read_only=True),
        AgentTool("meta.get_page_overview", "Get the combined overview (posts, comments, messages, insights) for a connected Meta page. Read-only.", "meta", GetPageOverviewInput, get_page_overview, read_only=True),
        AgentTool("meta.get_post_comments", "Get comments on a specific post on a connected Meta page. Read-only.", "meta_support", GetPostCommentsInput, get_post_comments, read_only=True),
        AgentTool("meta.get_page_messages", "Get direct messages for a connected Meta page. Read-only.", "meta_support", GetPageMessagesInput, get_page_messages, read_only=True),
    ]
