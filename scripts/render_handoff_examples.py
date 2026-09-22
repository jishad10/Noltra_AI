"""Render the JSON examples for AI_BACKEND_IMPLEMENTATION_HANDOFF_FOR_MAIN_BACKEND.md.

Every example is a real request sent through the FastAPI routes with the test
fixtures (tests/cos_fixtures.py): a synthetic agent catalog, a scripted model turn,
and a temporary idempotency store. Run from the repository root:

    .venv/Scripts/python.exe scripts/render_handoff_examples.py <output-dir>
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.deps import get_agent_catalog, get_analysis_cache, get_briefing_store, get_llm_client  # noqa: E402
from app.main import app  # noqa: E402
from src import action_refinement  # noqa: E402
from src.agent_catalog import AgentCatalogStore  # noqa: E402
from src.briefing_idempotency import FileBriefingStore  # noqa: E402
from src.config import settings  # noqa: E402
from src.idempotency import ResponseCache  # noqa: E402
from tests import cos_fixtures as fx  # noqa: E402
from tests.fakes import ScriptedLLM  # noqa: E402

SECRET = {"x-ai-actions-secret": "example-secret"}


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp())
    settings.ai_actions_shared_secret = "example-secret"
    settings.agent_catalog_auto_bootstrap = False
    settings.briefing_idempotency_path = str(tmp / "briefings.json")
    catalog = AgentCatalogStore(tmp / "catalog.json")
    catalog.apply_event("seed-layla", fx.LAYLA_ENTRY)
    llm = ScriptedLLM([])
    store = FileBriefingStore(tmp / "briefings.json")
    app.dependency_overrides[get_agent_catalog] = lambda: catalog
    app.dependency_overrides[get_analysis_cache] = lambda: ResponseCache(tmp / "analysis.json")
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_briefing_store] = lambda: store
    action_refinement._utcnow = lambda: datetime(2026, 9, 18, 6, 0, tzinfo=timezone.utc)
    client = TestClient(app)

    def save(name: str, request: dict, response) -> None:
        (out / f"{name}.request.json").write_text(json.dumps(request, indent=2, ensure_ascii=False), encoding="utf-8")
        (out / f"{name}.response.json").write_text(json.dumps({"status": response.status_code, "body": response.json()}, indent=2, ensure_ascii=False), encoding="utf-8")
        print(name, response.status_code)

    llm.script.append(fx.chat_turn())
    save("chat", fx.chat_job(), client.post("/api/v1/ai/jobs/analyze-source", headers=SECRET, json=fx.chat_job()))

    llm.script.append(fx.actionable_turn())
    save("actionable", fx.actionable_job(), client.post("/api/v1/ai/jobs/analyze-source", headers=SECRET, json=fx.actionable_job()))

    save("refine", fx.refine_request(), client.post("/api/v1/ai/actions/refine", headers=SECRET, json=fx.refine_request()))

    settings.briefing_narrative_llm_enabled = True
    llm.script.append(fx.today_narrative_turn())
    today = fx.briefing_request("TODAY")
    save("briefing_today", today, client.post("/api/v1/ai/briefings/generate", headers=SECRET, json=today))

    settings.briefing_narrative_llm_enabled = False
    for kind in ("TEAM_CHALLENGES", "WEEKLY_REVIEW"):
        request = fx.briefing_request(kind)
        save(f"briefing_{kind.lower()}", request, client.post("/api/v1/ai/briefings/generate", headers=SECRET, json=request))

    changed = copy.deepcopy(today)
    changed["facts"]["tasks"]["items"][0]["data"]["priority"] = "LOW"
    save("briefing_conflict", changed, client.post("/api/v1/ai/briefings/generate", headers=SECRET, json=changed))

    minimal = fx.briefing_request("TODAY", scope_hash="scope-member-ops", facts={
        "tasks": {"availability": "AVAILABLE", "items": []},
        "meetings": {"availability": "AVAILABLE", "items": []},
        "actionProposals": {"availability": "AVAILABLE", "items": []},
    })
    save("briefing_unavailable", minimal, client.post("/api/v1/ai/briefings/generate", headers=SECRET, json=minimal))


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "handoff_examples"))
