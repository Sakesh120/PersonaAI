from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
import requests
from starlette.background import BackgroundTask

from app.api.routes.models import router as models_router
from app.config.settings import settings
from app.services.hardware_service import hardware_service
from app.services.ollama_client import (
    SYSTEM_PROMPT,
    ask_ollama,
    chat_ollama,
    check_ollama,
    count_prompt_tokens,
    embed_texts,
    stream_ollama,
)
from app.services.context_manager import ContextBudgetError, ContextManager
from app.services.runtime_config import GenerationConfig, runtime_config

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="PersonaAI AI Service", version="0.1.0")
app.include_router(models_router)

# Persisted history is owned by the Node/SQLite layer and sent on each request.
MAX_HISTORY_MESSAGES = 20
context_manager = ContextManager()


class Message(BaseModel):
    role: str
    content: str

    @field_validator("role")
    @classmethod
    def normalize_role(cls, value: str) -> str:
        value = value.strip().lower()
        if value == "ai":
            value = "assistant"
        if value not in {"user", "assistant"}:
            raise ValueError("role must be 'user' or 'assistant'")
        return value


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    conversationId: str | None = "default"
    context: dict | None = None
    messages: list[Message] | None = None  # optional history sent by the caller
    think: bool = False                    # temporary switch for testing Fast vs Think


class ArchiveMessage(Message):
    sourceIndex: int = Field(..., ge=0)


class ArchiveRequest(BaseModel):
    conversationId: str
    messages: list[ArchiveMessage] = Field(..., min_length=2, max_length=40)
    existingTopics: list[str] = Field(default_factory=list)


class EmbeddingRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=40)


class ChatResponse(BaseModel):
    response: str
    conversationId: str
    route: str = "GENERAL"
    model: str = settings.ollama_model
    sources: list[dict] = Field(default_factory=list)
    metrics: dict | None = None


def _build_messages(request: ChatRequest, conversation_id: str) -> tuple[list[dict], list[dict]]:
    if request.messages is not None:
        history = [m.model_dump() for m in request.messages]
    else:
        history = []

    history = [
        message
        for message in history
        if isinstance(message, dict)
        and "role" in message
        and isinstance(message.get("content"), str)
        and message["content"].strip()
    ]

    # Guard against duplicating the current user message if a caller already included it.
    deduped_tail = False
    if (
        history
        and history[-1]["role"] == "user"
        and history[-1]["content"].strip() == request.message.strip()
    ):
        history = history[:-1]
        deduped_tail = True

    history = history[-MAX_HISTORY_MESSAGES:]

    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]

    if request.context:
        for key, value in request.context.items():
            if value is not None and str(value).strip():
                messages.append({
                    "role": "system",
                    "content": f"{key.replace('_', ' ').title()}:\n{value}",
                })

    messages.extend(history)
    messages.append({"role": "user", "content": request.message})

    logger = logging.getLogger("personaai.api")
    logger.info(
        "conversation=%s history_from_caller=%s history_count=%d deduped_tail=%s",
        conversation_id,
        request.messages is not None,
        len(history),
        deduped_tail,
    )

    return history, messages


def _prepare_messages(
    request: ChatRequest,
    conversation_id: str,
    generation_config: GenerationConfig,
) -> tuple[list[dict], list[dict]]:
    history, messages = _build_messages(request, conversation_id)
    allocation_started = time.perf_counter()
    try:
        allocation = context_manager.allocate(
            messages,
            num_ctx=generation_config.num_ctx,
            response_reserve=generation_config.num_predict,
            token_counter=lambda candidate: count_prompt_tokens(
                candidate,
                model=generation_config.model,
                num_ctx=generation_config.num_ctx,
                think=request.think,
                keep_alive=generation_config.keep_alive,
            ),
        )
    except ContextBudgetError as error:
        raise HTTPException(status_code=413, detail=str(error)) from error
    except requests.RequestException as error:
        raise HTTPException(
            status_code=502,
            detail=f"Could not validate chat context with Ollama: {error}",
        ) from error

    logging.getLogger("personaai.api").info(
        "context conversation=%s input_tokens=%d input_budget=%d usable_input_budget=%d "
        "response_reserve=%d "
        "safety_margin=%d history_dropped=%d context_lines_trimmed=%d "
        "context_messages_removed=%d prompt_assembly_ms=%.2f sources=%s",
        conversation_id,
        allocation.input_tokens,
        allocation.input_budget,
        allocation.available_input_budget,
        allocation.response_reserve,
        allocation.safety_margin,
        allocation.dropped_history_messages,
        allocation.trimmed_optional_context_lines,
        allocation.removed_optional_context_messages,
        (time.perf_counter() - allocation_started) * 1000,
        [
            message["content"].split(":", 1)[0]
            for message in allocation.messages
            if message.get("role") == "system" and message.get("content") != SYSTEM_PROMPT
        ],
    )
    return history, allocation.messages


@app.get("/api/health")
async def health() -> dict:
    ollama = check_ollama()
    cfg = runtime_config.get_config()
    installed_names = ollama.get("models") if ollama.get("available") else []
    configured_installed = (
        any(str(name).lower() == cfg["model"].lower() for name in (installed_names or []))
        if ollama.get("available")
        else None
    )
    availability = hardware_service.get_availability()
    return {
        "ok": True,
        "status": "healthy" if ollama.get("available") else "degraded",
        "service": "ai-service",
        "ollama": ollama,
        "model": cfg["model"],
        "num_ctx": cfg["num_ctx"],
        "configured_model_installed": configured_installed,
        "active_generations": cfg["active_generations"],
        "resource_availability": availability.to_dict(),
    }


@app.post("/api/chat")
def chat(request: ChatRequest) -> ChatResponse:  # plain def: runs in a thread pool
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="message is required")

    conversation_id = request.conversationId or "default"

    with runtime_config.acquire_generation() as gen_cfg:
        _history, messages = _prepare_messages(request, conversation_id, gen_cfg)
        try:
            result = chat_ollama(
                messages,
                think=request.think,
                model=gen_cfg.model,
                num_ctx=gen_cfg.num_ctx,
                keep_alive=gen_cfg.keep_alive,
                options={
                    "temperature": gen_cfg.temperature,
                    "num_predict": gen_cfg.num_predict,
                },
            )
        except requests.RequestException as error:
            raise HTTPException(status_code=502, detail=f"Ollama request failed: {error}")

        answer = result["content"]
        if not answer or not answer.strip():
            raise HTTPException(status_code=502, detail="Ollama returned an empty response")

        return ChatResponse(
            response=answer,
            conversationId=conversation_id,
            route="GENERAL",
            model=gen_cfg.model,
            sources=[],
            metrics=result.get("metrics"),
        )


@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest) -> StreamingResponse:
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="message is required")

    conversation_id = request.conversationId or "default"
    generation = runtime_config.acquire_generation()
    gen_cfg = generation.__enter__()
    generation_released = False

    def release_generation() -> None:
        nonlocal generation_released
        if not generation_released:
            generation.__exit__(None, None, None)
            generation_released = True

    prepared = False
    try:
        _history, messages = await asyncio.to_thread(
            _prepare_messages,
            request,
            conversation_id,
            gen_cfg,
        )
        prepared = True
    finally:
        if not prepared:
            release_generation()

    async def event_stream():
        try:
            async for chunk in stream_ollama(
                messages,
                think=request.think,
                model=gen_cfg.model,
                num_ctx=gen_cfg.num_ctx,
                keep_alive=gen_cfg.keep_alive,
                options={
                    "temperature": gen_cfg.temperature,
                    "num_predict": gen_cfg.num_predict,
                },
            ):
                yield chunk
        finally:
            release_generation()

    response_created = False
    try:
        response = StreamingResponse(
            event_stream(),
            media_type="text/plain; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
            background=BackgroundTask(release_generation),
        )
        response_created = True
        return response
    finally:
        if not response_created:
            release_generation()


@app.post("/api/memory/archive")
def generate_conversation_archive(request: ArchiveRequest) -> dict:
    """Create validated, topic-oriented archive updates without mutating persisted data."""
    from app.services.ollama_client import chat_ollama

    conversation = "\n".join(
        f"[{message.sourceIndex}] {message.role}: {message.content}"
        for message in request.messages
    )
    prompt = (
        "Extract only durable, useful conversational knowledge. Return a JSON object with "
        'a "chunks" array. Each chunk must have topic, summary, importantFacts, decisions, '
        "reasoning, constraints, unresolvedQuestions, sourceStartIndex, sourceEndIndex, "
        'and status ("current" or "superseded"). Make separate chunks for unrelated topics. '
        "Preserve the reasons behind decisions. Do not invent details, do not summarize casual "
        "small talk, and keep each summary self-contained. sourceStartIndex and sourceEndIndex "
        "must be message indexes shown in the transcript. Existing topics to update when "
        "applicable: "
        f"{json.dumps(request.existingTopics, ensure_ascii=False)}\n\n"
        f"Conversation {request.conversationId}:\n{conversation}"
    )
    cfg = runtime_config.acquire_generation()
    with cfg as generation_config:
        result = chat_ollama(
            [
                {
                    "role": "system",
                    "content": "You create accurate local conversation memory. Output JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
            options={
                "temperature": 0,
                "num_ctx": generation_config.num_ctx,
                "num_predict": min(generation_config.num_predict, 1200),
            },
            model=generation_config.model,
            num_ctx=generation_config.num_ctx,
            keep_alive=generation_config.keep_alive,
        )

    raw = result.get("content", "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as error:
        raise HTTPException(status_code=502, detail="Ollama returned invalid archive JSON") from error
    chunks = parsed.get("chunks") if isinstance(parsed, dict) else None
    if not isinstance(chunks, list):
        raise HTTPException(status_code=502, detail="Archive output must contain a chunks array")

    validated = []
    source_indices = {message.sourceIndex for message in request.messages}
    for chunk in chunks:
        if not isinstance(chunk, dict):
            raise HTTPException(status_code=502, detail="Archive output contains an invalid chunk")
        start = chunk.get("sourceStartIndex")
        end = chunk.get("sourceEndIndex")
        if (
            isinstance(start, bool) or not isinstance(start, int)
            or isinstance(end, bool) or not isinstance(end, int)
            or start not in source_indices
            or end < start
            or end not in source_indices
        ):
            raise HTTPException(status_code=502, detail="Archive output contains an invalid source range")
        for field in (
            "topic", "summary", "importantFacts", "decisions", "reasoning",
            "constraints", "unresolvedQuestions",
        ):
            value = chunk.get(field)
            if field in {"topic", "summary"}:
                if not isinstance(value, str) or not value.strip():
                    raise HTTPException(status_code=502, detail=f"Archive chunk has invalid {field}")
            elif not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise HTTPException(status_code=502, detail=f"Archive chunk has invalid {field}")
        status = chunk.get("status", "current")
        if status not in {"current", "superseded"}:
            raise HTTPException(status_code=502, detail="Archive chunk has invalid status")
        validated.append({**chunk, "status": status})
    if not validated:
        raise HTTPException(status_code=502, detail="Ollama returned no valid archive chunks")
    return {"conversationId": request.conversationId, "chunks": validated}


@app.post("/api/memory/embed")
def create_embeddings(request: EmbeddingRequest) -> dict:
    try:
        embeddings = embed_texts(request.texts)
    except requests.RequestException as error:
        raise HTTPException(
            status_code=503,
            detail=f"Local Ollama embedding request failed: {error}",
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    return {"embeddings": embeddings}


@app.get("/api/documents")
async def list_documents() -> list[dict]:
    return []


@app.post("/api/documents/upload")
async def upload_document() -> dict:
    return {"id": "doc-1", "name": "uploaded-file.txt", "createdAt": "2025-01-01T00:00:00Z"}


@app.post("/api/documents/search")
async def search_documents(query: str | None = None, limit: int = 5) -> list[dict]:
    return [{"id": "doc-1", "score": 0.0, "text": f"Document search placeholder for query: {query or 'none'}"}]


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: str) -> dict:
    return {"conversationId": conversation_id, "entries": []}


@app.post("/api/memory/search")
async def search_memory() -> dict:
    return {"conversationId": "default", "entries": []}


@app.post("/api/tools/execute")
async def execute_tool() -> dict:
    return {"ok": True, "result": "Tool service placeholder"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=True)