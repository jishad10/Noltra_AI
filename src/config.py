from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: str | None = None
    openai_model: str = "gpt-4o"
    max_tool_calls_per_agent_run: int = 6
    briefing_lookback_hours: int = 24

    backend_api_url: str = "https://mordechaib-backend.onrender.com"
    jwt_access_secret: str | None = None
    jwt_access_expires_in: str = "1d"

    # Service-to-service credential used exclusively for the backend's internal
    # AI gateway.  It is deliberately separate from user JWTs: an AI worker
    # must never receive an end-user access token or provider credentials.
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

    # Executive briefing idempotency (Chief of Staff contract §7). "file" is correct
    # for exactly one AI Backend instance; any multi-replica deployment must use
    # "redis" with a Redis instance shared by every replica.
    briefing_idempotency_backend: str = "file"
    briefing_idempotency_redis_url: str | None = None
    briefing_idempotency_path: str = "data/briefing_idempotency.json"
    briefing_idempotency_ttl_seconds: float = 30 * 24 * 3600
    # A generation that crashed releases nothing; its claim expires after this.
    briefing_inflight_ttl_seconds: float = 600.0
    # How long a duplicate request waits for an in-flight twin before a retryable 503.
    briefing_inflight_wait_seconds: float = 20.0
    # When false, briefings use only the deterministic, fact-grounded narrative.
    briefing_narrative_llm_enabled: bool = True

    @property
    def llm_configured(self) -> bool:
        return bool(self.openai_api_key)


settings = Settings()
