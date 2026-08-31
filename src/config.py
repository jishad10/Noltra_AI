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

    @property
    def llm_configured(self) -> bool:
        return bool(self.openai_api_key)


settings = Settings()
