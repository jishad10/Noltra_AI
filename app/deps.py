from __future__ import annotations

from fastapi import Request

from src.agent_catalog import AgentCatalogStore
from src.agents import AgentRunner
from src.llm import LLMClient
from src.memory import MemoryStore
from src.orchestrator import Orchestrator
from src.tools.registry import ToolRegistry

from .state import AppState


def get_state(request: Request) -> AppState:
    return request.app.state.noltra


def get_agent_catalog(request: Request) -> AgentCatalogStore:
    return get_state(request).agent_catalog


def get_registry(request: Request) -> ToolRegistry:
    return get_state(request).registry


def get_memory(request: Request) -> MemoryStore:
    return get_state(request).memory


def get_orchestrator(request: Request) -> Orchestrator:
    return get_state(request).orchestrator


def get_runner(request: Request) -> AgentRunner:
    return get_state(request).runner


def get_llm_client(request: Request) -> LLMClient:
    return get_state(request).llm_client
