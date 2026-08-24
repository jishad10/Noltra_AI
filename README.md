# Noltra AI Agent System

The AI agent layer for Noltra: an AI Chief of Staff orchestrator, six
specialized agents, a pluggable tool/API framework, a memory/business
context store, and a daily executive briefing generator - exposed over a
FastAPI HTTP API. Built from [NOLTRA_AI_AGENT_INSTRUCTIONS.md](NOLTRA_AI_AGENT_INSTRUCTIONS.md).

LLM provider: OpenAI (Chat Completions API, native function calling).

## Run it

```bash
uv sync
cp .env.example .env   # then fill in OPENAI_API_KEY
uv run main.py          # or: uv run uvicorn app.main:app --reload
```

The API is then live at `http://localhost:8000`, with interactive docs at
`http://localhost:8000/docs`. See [`API_REFERENCE.md`](API_REFERENCE.md)
for every endpoint's request/response shape and example payloads.

## Test

```bash
uv run pytest
```

Tests never call the real OpenAI API - a `ScriptedLLM` test double
(`tests/fakes.py`) drives the same tool-use loop deterministically.

## Layout

```
/src            Core AI agent library (framework-agnostic)
  tools/        Pluggable tool/API framework - one module per provider
  agents.py     Specialized agent definitions + shared tool-use runner
  orchestrator.py  AI Chief of Staff
  memory.py     Business context / conversation memory store
  briefing.py   Daily executive briefing generator
  llm.py        LLM client + shared tool-use loop
/app            FastAPI HTTP layer over /src
tests/          pytest suite (unit + FastAPI TestClient)
```
