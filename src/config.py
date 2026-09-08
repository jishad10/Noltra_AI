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

    @property
    def llm_configured(self) -> bool:
        return bool(self.openai_api_key)


settings = Settings()
