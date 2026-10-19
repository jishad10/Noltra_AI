from __future__ import annotations

from dataclasses import dataclass

from src.agent_catalog import AgentCatalogStore
from src.agents import AgentRunner
from src.briefing_idempotency import BriefingIdempotencyStore, ChatIdempotencyStore
from src.idempotency import ResponseCache
from src.llm import LLMClient, OpenAIChatClient
from src.memory import MemoryStore
from src.orchestrator import Orchestrator
from src.tools.registry import ToolRegistry, build_default_registry


@dataclass
class AppState:
    registry: ToolRegistry
    memory: MemoryStore
    llm_client: LLMClient
    runner: AgentRunner
    orchestrator: Orchestrator
    agent_catalog: AgentCatalogStore
    analysis_cache: ResponseCache
    briefing_store: BriefingIdempotencyStore
    chat_store: ChatIdempotencyStore


def build_app_state() -> AppState:
    registry = build_default_registry()
    memory = MemoryStore()
    llm_client = OpenAIChatClient()
    runner = AgentRunner(registry, llm_client)
    orchestrator = Orchestrator(registry, memory, llm_client)
    agent_catalog = AgentCatalogStore()
    analysis_cache = ResponseCache()
    briefing_store = BriefingIdempotencyStore()
    chat_store = ChatIdempotencyStore()
    return AppState(registry, memory, llm_client, runner, orchestrator, agent_catalog, analysis_cache, briefing_store, chat_store)
