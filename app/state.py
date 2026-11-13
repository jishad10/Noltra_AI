from __future__ import annotations

from dataclasses import dataclass

from src.agent_catalog import AgentCatalogStore
from src.agents import AgentRunner
from src.briefing_idempotency import BriefingIdempotencyStore, ChatIdempotencyStore, RedisIdempotencyStore
from src.config import settings
from src.idempotency import ResponseCache
from src.llm import LLMClient, OpenAIChatClient
from src.memory import MemoryStore
from src.tools.registry import ToolRegistry, build_default_registry


@dataclass
class AppState:
    registry: ToolRegistry
    memory: MemoryStore
    llm_client: LLMClient
    runner: AgentRunner
    agent_catalog: AgentCatalogStore
    analysis_cache: ResponseCache
    briefing_store: BriefingIdempotencyStore | RedisIdempotencyStore
    chat_store: ChatIdempotencyStore | RedisIdempotencyStore


def build_app_state() -> AppState:
    registry = build_default_registry()
    memory = MemoryStore()
    llm_client = OpenAIChatClient()
    runner = AgentRunner(registry, llm_client)
    agent_catalog = AgentCatalogStore()
    analysis_cache = ResponseCache()
    if settings.redis_url:
        # Shared by every replica, on any host.
        briefing_store = RedisIdempotencyStore.from_url(
            settings.redis_url, "briefing", lease_seconds=settings.briefing_lease_seconds, ttl_seconds=settings.briefing_idempotency_ttl_seconds
        )
        chat_store = RedisIdempotencyStore.from_url(
            settings.redis_url, "chat", lease_seconds=settings.chat_lease_seconds, ttl_seconds=settings.chat_idempotency_ttl_seconds
        )
    else:
        # Shared by every process on this host (the mounted data volume).
        briefing_store = BriefingIdempotencyStore()
        chat_store = ChatIdempotencyStore()
    return AppState(registry, memory, llm_client, runner, agent_catalog, analysis_cache, briefing_store, chat_store)
