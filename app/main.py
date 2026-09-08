from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .routers import agents, ai_jobs, briefing, chat, health, memory, recordings, tools
from .state import build_app_state


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.noltra = build_app_state()
    yield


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
app.include_router(chat.router)
app.include_router(agents.router)
app.include_router(tools.router)
app.include_router(memory.router)
app.include_router(briefing.router)
app.include_router(recordings.router)
app.include_router(ai_jobs.router)


@app.get("/", include_in_schema=False)
def root() -> dict[str, str]:
    return {"name": "Noltra AI Agent API", "docs": "/docs"}
