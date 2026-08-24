from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ..deps import get_memory, get_registry
from ..schemas import (
    ConversationTurnOut,
    EntityFactIn,
    EntityFactOut,
    MemoryContextOut,
    ToolCallLogOut,
)

router = APIRouter(prefix="/api/v1/memory", tags=["memory"])


@router.get(
    "/{organization_id}/context",
    response_model=MemoryContextOut,
    summary="Get relevant business context for a query",
    description="The same context-retrieval call the orchestrator makes before every LLM turn.",
)
def get_context(organization_id: str, query: str = Query("", description="Text to retrieve relevant context for"), memory=Depends(get_memory)) -> MemoryContextOut:
    return MemoryContextOut(organization_id=organization_id, context=memory.get_relevant_context(organization_id, query))


@router.get(
    "/{organization_id}/conversations",
    response_model=list[ConversationTurnOut],
    summary="List recent conversation turns",
)
def list_conversations(organization_id: str, limit: int = Query(20, ge=1, le=200), memory=Depends(get_memory)) -> list[ConversationTurnOut]:
    return [ConversationTurnOut(**t) for t in memory.list_conversations(organization_id, limit)]


@router.get(
    "/{organization_id}/facts",
    response_model=list[EntityFactOut],
    summary="List stored entity facts (customers, deals, contacts)",
)
def list_facts(organization_id: str, memory=Depends(get_memory)) -> list[EntityFactOut]:
    return [EntityFactOut(**f) for f in memory.list_entity_facts(organization_id)]


@router.post(
    "/{organization_id}/facts",
    response_model=EntityFactOut,
    summary="Upsert an entity fact",
    description='Store a durable fact about a customer/deal/contact, e.g. "prefers email over calls".',
)
def upsert_fact(organization_id: str, payload: EntityFactIn, memory=Depends(get_memory)) -> EntityFactOut:
    memory.upsert_entity_fact(organization_id, payload.entity_type, payload.entity_id, payload.fact)
    match = [
        f
        for f in memory.list_entity_facts(organization_id)
        if f["type"] == payload.entity_type and f["id"] == payload.entity_id and f["fact"] == payload.fact
    ]
    return EntityFactOut(**match[-1])


@router.get(
    "/{organization_id}/tool-calls",
    response_model=list[ToolCallLogOut],
    summary="Audit log of tool calls for this organization",
    description="Full observability trail (input, success/failure, duration) for every tool invocation - the data source for ROI/automation metrics.",
)
def list_tool_calls(organization_id: str, limit: int = Query(100, ge=1, le=1000), registry=Depends(get_registry)) -> list[ToolCallLogOut]:
    logs = [l for l in registry.logs if l.organization_id == organization_id][-limit:][::-1]
    return [ToolCallLogOut.model_validate(l) for l in logs]
