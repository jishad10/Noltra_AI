from __future__ import annotations

from . import calendar, crm, email, meta, tasks
from .base import AgentTool, ToolRegistry

__all__ = ["AgentTool", "ToolRegistry", "build_default_registry"]

# Every read goes to Main Backend; every write is a proposal (see tools/backend.py).
_CATEGORY_MODULES = (crm, tasks, calendar, email, meta)


def build_default_registry() -> ToolRegistry:
    """Adding a new integration = add a module to _CATEGORY_MODULES. No other code changes."""
    registry = ToolRegistry()
    for module in _CATEGORY_MODULES:
        for tool in module.build_tools():
            registry.register(tool)
    return registry
