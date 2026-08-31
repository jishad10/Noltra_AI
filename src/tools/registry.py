from __future__ import annotations

from . import calendar, crm, email, meta, reminders, support, tasks
from .base import AgentTool, ToolRegistry
from .store import MockDataStore

__all__ = ["AgentTool", "ToolRegistry", "MockDataStore", "build_default_registry"]

_CATEGORY_MODULES = (crm, tasks, calendar, reminders, support, email, meta)


def build_default_registry(store: MockDataStore | None = None) -> ToolRegistry:
    """Adding a new integration = add a module to _CATEGORY_MODULES. No other code changes."""
    store = store or MockDataStore()
    registry = ToolRegistry()
    for module in _CATEGORY_MODULES:
        for tool in module.build_tools(store):
            registry.register(tool)
    return registry
