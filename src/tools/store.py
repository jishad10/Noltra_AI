from __future__ import annotations

from itertools import count
from typing import Any

from ..types import ToolContext


class MockDataStore:
    """In-memory stand-in for the underlying provider (CRM/tasks/calendar/etc.).

    The AgentTool interface never changes when a real provider replaces this —
    only the execute_fn bodies in each tools/<category>.py module would change.
    """

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self._ids = count(1)

    def table(self, name: str) -> list[dict[str, Any]]:
        return self.tables.setdefault(name, [])

    def next_id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids)}"

    def add(self, table: str, row: dict[str, Any]) -> dict[str, Any]:
        self.table(table).append(dict(row))
        return row

    def find(self, table: str, ctx: ToolContext, row_id: str | None = None) -> list[dict[str, Any]]:
        rows = [r for r in self.table(table) if r["organization_id"] == ctx.organization_id]
        return [r for r in rows if row_id is None or r.get("id") == row_id]

    def update(self, table: str, ctx: ToolContext, row_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        for row in self.table(table):
            if row["organization_id"] == ctx.organization_id and row.get("id") == row_id:
                row.update({k: v for k, v in changes.items() if v is not None})
                return row
        return None
