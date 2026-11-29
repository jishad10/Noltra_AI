from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.knowledge import Embedder, KnowledgeError, decode_file, ingest_document

from ..auth import require_service_secret

router = APIRouter(prefix="/api/v1", tags=["main backend contract"])

# 15 MB of file is ~20 MB of base64.
_MAX_BASE64_CHARS = 21 * 1024 * 1024


class KnowledgeIngestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    organization_id: str = Field(alias="organizationId", min_length=1, max_length=200)
    document_id: str = Field(alias="documentId", min_length=1, max_length=200)
    file_name: str = Field(alias="fileName", min_length=1, max_length=300)
    mime_type: str | None = Field(default=None, alias="mimeType", max_length=200)
    content_base64: str = Field(alias="contentBase64", min_length=1, max_length=_MAX_BASE64_CHARS)


class KnowledgeChunkOut(BaseModel):
    index: int
    text: str
    embedding: list[float]


class KnowledgeIngestResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    document_id: str = Field(alias="documentId")
    embedding_model: str = Field(alias="embeddingModel")
    dimensions: int
    text_chars: int = Field(alias="textChars")
    truncated: bool
    chunks: list[KnowledgeChunkOut]


@router.post(
    "/ai/knowledge/ingest",
    response_model=KnowledgeIngestResponse,
    response_model_by_alias=True,
    dependencies=[Depends(require_service_secret)],
    summary="Extract, chunk and embed one knowledge-base document (Main Backend stores the result)",
    responses={
        400: {"description": "Invalid base64"},
        413: {"description": "File too large"},
        415: {"description": "Unsupported file type"},
        422: {"description": "No readable text (encrypted or scanned file)"},
        503: {"description": "Embedding model unavailable (retryable)"},
    },
)
async def ingest(payload: KnowledgeIngestRequest) -> Any:
    try:
        data = decode_file(payload.content_base64)
        result = await ingest_document(payload.file_name, data, Embedder())
    except KnowledgeError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return {"documentId": payload.document_id, **result}
