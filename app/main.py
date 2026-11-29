from __future__ import annotations

import utils.http_session
import utils.transport
import utils.session
import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.agent_catalog import AgentCatalogError, fetch_and_reconcile
from src.config import settings

from .routers import agents, ai_chat, ai_jobs, attention, executive_briefing, health, knowledge, memory, recordings, tools
from .state import build_app_state

logger = logging.getLogger(__name__)


async def _reconcile_agent_catalog_periodically(app: FastAPI) -> None:
    """Contract §0.1: reconcile "periodically", not just once at startup."""
    while True:
        await asyncio.sleep(settings.agent_catalog_reconcile_interval_seconds)
        catalog = app.state.noltra.agent_catalog
        try:
            count = await fetch_and_reconcile(catalog)
            catalog.ready = True  # covers a later reconcile succeeding after startup's failed
            logger.info("Agent catalog reconciled: %d agent(s).", count)
        except AgentCatalogError as exc:
            logger.warning("Agent catalog reconciliation skipped: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.noltra = build_app_state()

    # Gated behind agent_catalog_auto_bootstrap. A catalog persisted by an earlier
    # complete reconciliation is usable immediately after a restart; one that has
    # never been reconciled keeps `ready` False, so analyze-source retries the sync
    # and answers a retryable 503 instead of an empty `actions: []`.
    reconcile_task: asyncio.Task | None = None
    if settings.agent_catalog_auto_bootstrap:
        catalog = app.state.noltra.agent_catalog
        catalog.ready = catalog.last_reconciled_at is not None
        try:
            count = await fetch_and_reconcile(catalog)
            catalog.ready = True
            logger.info("Agent catalog bootstrapped: %d agent(s).", count)
        except AgentCatalogError as exc:
            logger.warning("Agent catalog bootstrap failed - analyze-source will 503 until it succeeds: %s", exc)
        reconcile_task = asyncio.create_task(_reconcile_agent_catalog_periodically(app))

    try:
        yield
    finally:
        if reconcile_task is not None:
            reconcile_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reconcile_task


app = FastAPI(
    title="Noltra AI Agent API",
    description=(
        "AI orchestration layer for Noltra: an AI Chief of Staff orchestrator, six specialized "
        "agents, a pluggable tool/API framework, and a memory + daily briefing system. See "
        "NOLTRA_AI_AGENT_INSTRUCTIONS.md for the full design."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(agents.router)
app.include_router(tools.router)
app.include_router(memory.router)
app.include_router(recordings.router)
app.include_router(ai_jobs.router)
app.include_router(executive_briefing.router)
app.include_router(attention.router)
app.include_router(knowledge.router)
app.include_router(ai_chat.router)
ai_chat.publish_request_schema(app)


@app.get("/", include_in_schema=False)
def root() -> dict[str, str]:
    return {"name": "Noltra AI Agent API", "docs": "/docs"}
