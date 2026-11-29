"""Organization knowledge base: the document pipeline and semantic search.

Ingest (`POST /api/v1/ai/knowledge/ingest`, called by Main Backend when an
organizer uploads a document): extract the text (PDF, DOCX, TXT, MD, CSV),
split it into overlapping, paragraph-aware chunks, and embed each chunk.
Main Backend stores the chunks and vectors (it is the source of truth); this
service keeps nothing.

Search (chat lookup `search_knowledge_base`): embed the question with the same
model and dimensions, and let Main Backend rank the organization's chunks by
cosine similarity (`POST /api/v1/ai-internal/organizations/{org}/knowledge/search`).
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import re
import zipfile
from typing import Any

from docx import Document
from docx.table import Table
from pypdf import PasswordType, PdfReader

from .config import settings

logger = logging.getLogger(__name__)

SEARCH_TOOL = "search_knowledge_base"
MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_TEXT_CHARS = 400_000
MAX_CHUNKS = 400
CHUNK_CHARS = 1_200
CHUNK_OVERLAP = 200
_EMBED_BATCH = 64
_MAX_DOCX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
_TEXT_TYPES = {".txt", ".md", ".markdown", ".csv"}


class KnowledgeError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _suffix(name: str) -> str:
    match = re.search(r"(\.[A-Za-z0-9]+)$", name or "")
    return match.group(1).lower() if match else ""


def extract_text(file_name: str, data: bytes) -> str:
    """Plain text of a document. Blocking (CPU work): call from a worker thread."""
    if not data:
        raise KnowledgeError(422, "The file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise KnowledgeError(413, "The file is larger than 15 MB.")
    suffix = _suffix(file_name)
    if data.startswith(b"%PDF") or suffix == ".pdf":
        return _pdf_text(data)
    if suffix == ".docx" or (data.startswith(b"PK") and _is_docx(data)):
        return _docx_text(data)
    if suffix in _TEXT_TYPES:
        return _plain_text(data)
    raise KnowledgeError(415, "Only PDF, DOCX, TXT, MD and CSV documents can be added to the knowledge base.")


def _plain_text(data: bytes) -> str:
    # UTF-16 only with a byte-order mark: without one it "decodes" any even-length
    # bytes into nonsense. Otherwise UTF-8, then Windows-1252 (most legacy files).
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")[:MAX_TEXT_CHARS]
    if b"\x00" in data[:4096]:
        raise KnowledgeError(415, "This file is not plain text.")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)[:MAX_TEXT_CHARS]
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")[:MAX_TEXT_CHARS]


def _is_docx(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return "word/document.xml" in archive.namelist()
    except zipfile.BadZipFile:
        return False


def _pdf_text(data: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        locked = reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED
    except Exception as exc:  # pypdf raises several types for a corrupt or exotic file
        raise KnowledgeError(422, "The PDF could not be read.") from exc
    if locked:
        raise KnowledgeError(422, "The PDF is password-protected.")
    pages: list[str] = []
    length = 0
    for number, page in enumerate(reader.pages, start=1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:  # one malformed page must not lose the whole document
            continue
        if text:
            pages.append(f"[Page {number}]\n{text}")
            length += len(text)
        if length >= MAX_TEXT_CHARS:
            break
    return "\n\n".join(pages)[:MAX_TEXT_CHARS]


def _docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > _MAX_DOCX_UNCOMPRESSED_BYTES:
                raise KnowledgeError(413, "The document is too large once uncompressed.")
        document = Document(io.BytesIO(data))
    except KnowledgeError:
        raise
    except Exception as exc:  # not a zip, or a zip without word/document.xml
        raise KnowledgeError(422, "The Word document could not be read.") from exc
    lines: list[str] = []
    length = 0
    for block in document.iter_inner_content():
        block_lines = (
            [" | ".join(cell.text.strip() for cell in row.cells) for row in block.rows]
            if isinstance(block, Table)
            else [block.text]
        )
        lines.extend(block_lines)
        length += sum(len(line) for line in block_lines)
        if length >= MAX_TEXT_CHARS:
            break
    return "\n".join(lines).strip()[:MAX_TEXT_CHARS]


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Paragraph-aware chunks of about `size` characters; a paragraph longer than
    `size` is split on sentence (then word) boundaries. Consecutive chunks share
    up to `overlap` characters so an answer spanning a boundary is not lost."""
    paragraphs = [" ".join(p.split()) for p in re.split(r"\n\s*\n", text.replace("\r", "")) if p.strip()]
    pieces: list[str] = []
    # Long paragraphs (a PDF page is often one) are packed short of `size`, so the
    # overlap carried from the previous chunk still fits in front of the next piece.
    piece_size = max(size // 2, size - overlap - 2)
    for paragraph in paragraphs:
        if len(paragraph) <= piece_size:
            pieces.append(paragraph)
            continue
        sentences = re.split(r"(?<=[.!?])\s+", paragraph)
        current = ""
        for sentence in sentences:
            while len(sentence) > piece_size:  # one enormous "sentence": cut on a word boundary
                cut = sentence.rfind(" ", 0, piece_size)
                cut = cut if cut > piece_size // 2 else piece_size
                if current:
                    pieces.append(current)
                    current = ""
                pieces.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip()
            if len(current) + len(sentence) + 1 > piece_size and current:
                pieces.append(current)
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        if current:
            pieces.append(current)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) + 2 > size:
            chunks.append(current)
            tail = current[-overlap:]
            space = tail.find(" ")
            tail = tail[space + 1:] if 0 <= space < len(tail) - 1 else ""
            current = f"{tail}\n\n{piece}".strip() if tail and len(tail) + len(piece) + 2 <= size else piece
        else:
            current = f"{current}\n\n{piece}".strip()
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------


class Embedder:
    """OpenAI embeddings at a fixed, small dimension so Main Backend can rank
    thousands of chunks per organization without a dedicated vector database."""

    def __init__(self, model: str | None = None, dimensions: int | None = None) -> None:
        self.model = model or settings.knowledge_embedding_model
        self.dimensions = dimensions or settings.knowledge_embedding_dimensions
        self._client = None

    @property
    def configured(self) -> bool:
        return settings.llm_configured

    def _get(self):
        if self._client is None:
            if not settings.llm_configured:
                raise KnowledgeError(503, "Embeddings need OPENAI_API_KEY on the AI service.")
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        return self._client

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), _EMBED_BATCH):
            batch = texts[start:start + _EMBED_BATCH]
            try:
                response = await self._get().embeddings.create(model=self.model, input=batch, dimensions=self.dimensions)
            except KnowledgeError:
                raise
            except Exception as exc:
                logger.warning("Embedding request failed: %s", type(exc).__name__)
                raise KnowledgeError(503, "The embedding model is unavailable right now.") from exc
            if len(response.data) != len(batch):
                raise KnowledgeError(503, "The embedding model returned an incomplete result.")
            vectors.extend([round(float(v), 6) for v in item.embedding] for item in sorted(response.data, key=lambda d: d.index))
        return vectors


def decode_file(content_base64: str) -> bytes:
    try:
        return base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise KnowledgeError(400, "contentBase64 is not valid base64.") from exc


async def ingest_document(file_name: str, data: bytes, embedder: Embedder) -> dict[str, Any]:
    import asyncio

    text = await asyncio.to_thread(extract_text, file_name, data)
    if not text.strip():
        raise KnowledgeError(422, "No text could be read from this document (a scanned PDF needs OCR first).")
    all_chunks = chunk_text(text)
    chunks = all_chunks[:MAX_CHUNKS]
    vectors = await embedder.embed(chunks)
    return {
        "embeddingModel": embedder.model,
        "dimensions": embedder.dimensions,
        "textChars": len(text),
        "truncated": len(all_chunks) > MAX_CHUNKS or len(text) >= MAX_TEXT_CHARS,
        "chunks": [{"index": i, "text": chunk, "embedding": vector} for i, (chunk, vector) in enumerate(zip(chunks, vectors))],
    }


# ---------------------------------------------------------------------------
# Chat lookup
# ---------------------------------------------------------------------------

def knowledge_available() -> bool:
    """Search needs both embeddings (OpenAI) and Main Backend's service secret."""
    return settings.llm_configured and bool(settings.ai_actions_shared_secret)


SEARCH_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": SEARCH_TOOL,
        "description": (
            "Search the organization's knowledge base - the documents the business uploaded to Noltra (policies, price lists, "
            "product sheets, contracts, playbooks, FAQs) - and return the most relevant passages with their document titles. "
            "Use it for any question the company's own documents may answer. Read-only."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The question or topic, in the organizer's words plus key terms."},
                "limit": {"type": "integer", "description": "1 to 8 passages, default 5"},
            },
            "required": ["query"],
        },
    },
}

KNOWLEDGE_RULES = """
- search_knowledge_base: the company's own uploaded documents. When a question may be answered by them (prices, policies, terms, product details, procedures), search first and answer from the passages, naming the document ("According to the Pricing Sheet 2026 ..."). If nothing relevant is found, say so before answering from general knowledge."""


async def search_knowledge(scope: Any, embedder: Embedder, args: dict[str, Any]) -> dict[str, Any]:
    query = " ".join(str(args.get("query") or "").split())[:1_000]
    if not query:
        return {"error": "Give a query."}
    limit = args.get("limit") if isinstance(args.get("limit"), int) and not isinstance(args.get("limit"), bool) else 5
    limit = max(1, min(8, limit))
    vector = (await embedder.embed([query]))[0]
    body = await scope.client.search_knowledge(scope.organization_id, scope.requester_user_id, vector, embedder.model, limit)
    passages = []
    for raw in body.get("items") if isinstance(body.get("items"), list) else []:
        if isinstance(raw, dict) and isinstance(raw.get("text"), str):
            score = raw.get("score")
            passages.append({
                "document": raw.get("documentTitle") if isinstance(raw.get("documentTitle"), str) else "Untitled document",
                "passage": raw["text"][:2_000],
                "score": round(float(score), 3) if isinstance(score, (int, float)) and not isinstance(score, bool) else None,
            })
    if not passages:
        return {"passages": [], "rule": "Nothing relevant in the knowledge base: say so, then answer from general knowledge if appropriate."}
    return {"passages": passages, "rule": "Answer from these passages and name the document; do not invent details they do not contain."}
