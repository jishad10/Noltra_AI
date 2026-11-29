from __future__ import annotations

import re
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: str | None = None
    openai_model: str = "gpt-4o"
    # Knowledge base embeddings. Main Backend stores the vectors and ranks them,
    # so the dimension is kept small; changing either value needs a re-ingest.
    knowledge_embedding_model: str = "text-embedding-3-small"
    knowledge_embedding_dimensions: int = 256
    max_tool_calls_per_agent_run: int = 6
    briefing_lookback_hours: int = 24

    backend_api_url: str = "https://mordechaib-backend.onrender.com"
    jwt_access_secret: str | None = None
    jwt_access_expires_in: str = "1d"

    # Service-to-service credential used exclusively for the backend's internal
    # AI gateway.  It is deliberately separate from user JWTs. The one place a
    # chat turn uses an end-user access token is the organizer's own dashboards
    # (chat_business.py): Main Backend forwards the organizer's token with a
    # streamed turn, it is verified against the turn's requester with
    # `jwt_access_secret`, used for read-only GETs during that turn only, and
    # never stored or logged. Provider credentials never reach this service.
    ai_actions_shared_secret: str | None = None
    ai_service_timeout_seconds: float = 30.0

    # Agent catalog synchronization (MVP API contract §0): a durable local read
    # model of the Main Backend agent catalog, JSON-file backed for this MVP.
    agent_catalog_store_path: str = "data/agent_catalog.json"
    main_backend_agent_catalog_path: str = "/api/v1/ai-internal/agents"
    agent_catalog_bootstrap_limit: int = 100
    agent_catalog_reconcile_interval_seconds: float = 900.0
    # Main Backend owns agent identities.  Bootstrap is on by default so a fresh
    # AI Backend instance loads existing ACTIVE agents before it analyzes a
    # source; otherwise action proposals would be silently dropped because no
    # valid proposedByAgent can be selected.  Deployments can still explicitly
    # disable it only while their catalog endpoint is unavailable.
    agent_catalog_auto_bootstrap: bool = True

    # analyze-source idempotency (integration contract §10): the first successful
    # response per idempotencyKey is replayed for queue retries.
    analysis_cache_enabled: bool = True
    analysis_cache_path: str = "data/analysis_cache.json"
    analysis_cache_max_entries: int = 1000
    analysis_cache_ttl_seconds: float = 7 * 24 * 3600

    # Executive briefings (POST /api/v1/ai/briefings/generate). Main Backend waits
    # 60s, so the model gets 40s and a duplicate waits at most 50s for the first
    # attempt. The lease outlives one attempt so a crashed one is retried.
    briefing_idempotency_db_path: str = "data/briefing_idempotency.sqlite3"
    briefing_idempotency_ttl_seconds: float = 7 * 24 * 3600
    briefing_llm_timeout_seconds: float = 40.0
    briefing_lease_seconds: float = 75.0
    briefing_wait_seconds: float = 50.0

    # Shared idempotency for chat turns and briefings. Unset: SQLite on the data
    # volume (one host). Set it (Main Backend's Redis works - every key carries
    # `redis_key_prefix`) whenever replicas run on more than one host.
    redis_url: str | None = None
    redis_key_prefix: str = "noltra-ai:idempotency:"
    # Multipart chat requests must declare their size up front (HTTP 411 otherwise),
    # so an oversized upload is refused before its body is read.
    chat_require_content_length: bool = True

    # AI chat turns (POST /api/v1/ai/chat). The model budget (all model calls of
    # one turn) and the duplicate wait must stay inside Main Backend's HTTP
    # timeout; the lease outlives one attempt so a crashed one is retried.
    chat_idempotency_db_path: str = "data/chat_idempotency.sqlite3"
    chat_idempotency_ttl_seconds: float = 7 * 24 * 3600
    chat_llm_timeout_seconds: float = 25.0
    chat_lease_seconds: float = 45.0
    chat_wait_seconds: float = 30.0
    chat_history_timeout_seconds: float = 5.0
    chat_history_page_limit: int = 50
    # Read-only CRM/calendar lookups during a chat turn (Customer and Calendar
    # Context API). Only used when Main Backend sends `requester.userId`. Each
    # lookup has its own HTTP timeout; a failed lookup falls back to asking.
    chat_context_timeout_seconds: float = 5.0
    # The organizer's dashboards (ROI, tasks, workforce, CRM revenue) are
    # aggregations over the organization's data, so they get a longer timeout.
    chat_business_timeout_seconds: float = 8.0
    # A CRM edit needs objects, fields and the record before it can be submitted.
    chat_max_lookup_rounds: int = 4
    chat_availability_buffer_minutes: int = 15
    chat_availability_suggestion_limit: int = 5
    # Put the confirmed Main Backend customer id on task/meeting proposals and
    # clarification drafts as `customerId` (contract §8.1). Main Backend accepts
    # it, checks it against the organization and maps it to `contactIds`. Set
    # CHAT_EMIT_CUSTOMER_ID=false only against an older Main Backend that rejects
    # unknown payload fields.
    chat_emit_customer_id: bool = True
    # `reply.content` format sent to Main Backend: "html" (a safe fragment using only
    # p, br, ul, ol, li, strong) or "text". The engine always works in plain text.
    chat_reply_format: Literal["html", "text"] = "html"

    # Files uploaded to POST /api/v1/ai/chat: the combined size of the files, matching
    # Main Backend's limit and client_max_body_size in NGINX_SETUP.md - raise them together.
    chat_max_upload_bytes: int = 20 * 1024 * 1024
    chat_max_attachments: int = 5
    # Images are decoded before the turn starts; this bounds that work (and refuses
    # decompression bombs, whose header claims an enormous size).
    chat_max_image_pixels: int = 50_000_000
    # Each file's text is re-sent on every model call of the turn, so this bounds cost.
    chat_max_attachment_text_chars: int = 50_000

    @field_validator("backend_api_url")
    @classmethod
    def _backend_origin(cls, value: str) -> str:
        """Main Backend's origin only. Every path the AI calls already starts with
        `/api/v1`, so a configured `.../api` or `.../api/v1` would double it."""
        return re.sub(r"(?:/api(?:/v1)?)?/*$", "", value.strip())

    @property
    def llm_configured(self) -> bool:
        return bool(self.openai_api_key)


settings = Settings()
