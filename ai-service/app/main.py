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
    embed_texts,
    stream_ollama,
)
from app.services.context_manager import ContextAllocation, ContextBudgetError, ContextManager, PromptTooLongError
from app.services.runtime_config import GenerationConfig, runtime_config
from app.services.smart_context_selector import SelectionDiagnostics, SmartContextSelector, smart_context_selector
from app.services.token_estimator import (
    ApproximateTokenEstimator,
    default_token_estimator,
    token_calibration_tracker,
)

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="PersonaAI AI Service", version="0.1.0")
app.include_router(models_router)

# Persisted history is owned by the Node/SQLite layer and sent on each request.
MAX_HISTORY_MESSAGES = 20
MAX_OVERFLOW_RETRIES = 3
token_calibration = token_calibration_tracker
token_estimator = default_token_estimator
context_manager = ContextManager(token_estimator=token_estimator)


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
    candidates: list[dict] | None = None   # optional unified candidate pool with provenance/scores
    think: bool = False                    # temporary switch for testing Fast vs Think
    useSmartContext: bool | None = None    # optional per-request override for validation/comparison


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


def _build_messages(
    request: ChatRequest,
    conversation_id: str,
) -> tuple[list[dict], list[dict], SelectionDiagnostics]:
    legacy_history = [m.model_dump() for m in request.messages] if request.messages is not None else []
    use_smart_context = (
        settings.smart_context_enabled
        if request.useSmartContext is None
        else request.useSmartContext
    )

    selection = smart_context_selector.select(
        query=request.message,
        system_prompt=SYSTEM_PROMPT,
        raw_candidates=request.candidates,
        legacy_history=legacy_history,
        legacy_context=request.context,
        token_estimator=token_estimator,
        enabled_override=use_smart_context,
    )
    selected_history = [
        {"role": item.role if item.role in {"user", "assistant"} else "user", "content": item.content}
        for item in selection.selected_candidates
        if item.source_type == "conversation_history"
    ]

    logger = logging.getLogger("personaai.api")
    logger.info(
        "conversation=%s history_from_caller=%s history_count=%d smart_context=%s",
        conversation_id,
        request.messages is not None,
        len(selected_history),
        json.dumps(selection.diagnostics.to_log_dict(), separators=(",", ":")),
    )

    return selected_history, selection.messages, selection.diagnostics


def _next_overflow_margin(
    current_extra_margin: int,
    allocation: ContextAllocation,
    error: PromptTooLongError,
    num_ctx: int,
) -> int:
    step = max(64, int(num_ctx * 0.1))
    if error.prompt_tokens is not None and error.context_limit is not None:
        observed_excess = error.prompt_tokens - (error.context_limit - allocation.response_reserve)
        if observed_excess > 0:
            step = max(step, observed_excess + 16)
    return current_extra_margin + step


def _record_token_calibration(
    model: str,
    num_ctx: int,
    allocation: ContextAllocation,
    metrics: dict | None,
    *,
    think: bool = False,
) -> None:
    actual_prompt_tokens = metrics.get("prompt_tokens") if isinstance(metrics, dict) else None
    raw_estimated_tokens = (
        token_estimator.estimate_raw(allocation.messages, think=think)
        if isinstance(token_estimator, ApproximateTokenEstimator)
        else allocation.input_tokens
    )
    token_calibration.record(
        model=model,
        num_ctx=num_ctx,
        estimated_prompt_tokens=allocation.input_tokens,
        actual_prompt_tokens=actual_prompt_tokens,
        raw_estimated_prompt_tokens=raw_estimated_tokens,
    )


def _prepare_messages(
    request: ChatRequest,
    conversation_id: str,
    generation_config: GenerationConfig,
    *,
    extra_safety_margin: int = 0,
    return_allocation: bool = False,
) -> tuple[list[dict], list[dict]] | tuple[list[dict], list[dict], ContextAllocation]:
    build_started = time.perf_counter()
    history, messages, selection_diagnostics = _build_messages(request, conversation_id)
    build_ms = (time.perf_counter() - build_started) * 1000

    allocation_started = time.perf_counter()
    try:
        allocation = context_manager.allocate(
            messages,
            num_ctx=generation_config.num_ctx,
            response_reserve=generation_config.num_predict,
            model=generation_config.model,
            think=request.think,
            extra_safety_margin=extra_safety_margin,
        )
    except ContextBudgetError as error:
        raise HTTPException(status_code=413, detail=str(error)) from error

    allocation_ms = (time.perf_counter() - allocation_started) * 1000
    calibration_factor = token_calibration.get_factor(generation_config.model)
    logging.getLogger("personaai.api").info(
        "context conversation=%s model=%s num_ctx=%d input_tokens=%d input_budget=%d usable_input_budget=%d "
        "response_reserve=%d safety_margin=%d history_dropped=%d context_lines_trimmed=%d "
        "context_messages_removed=%d prompt_build_ms=%.2f selection_ms=%.2f selector_enabled=%s "
        "selector_selected=%d selector_rejected_irrelevant=%d selector_duplicates_removed=%d "
        "selector_trimmed=%d token_estimate_calls=%d token_count_cache_hits=%d "
        "token_count_overflows=%d estimation_mode=local_approximate calibration_factor=%.4f "
        "token_estimate_total_ms=%.2f prompt_assembly_ms=%.2f system_context_labels=%s",
        conversation_id,
        generation_config.model,
        generation_config.num_ctx,
        allocation.input_tokens,
        allocation.input_budget,
        allocation.available_input_budget,
        allocation.response_reserve,
        allocation.safety_margin,
        allocation.dropped_history_messages,
        allocation.trimmed_optional_context_lines,
        allocation.removed_optional_context_messages,
        build_ms,
        selection_diagnostics.selection_ms,
        selection_diagnostics.enabled,
        selection_diagnostics.selected_count,
        selection_diagnostics.rejected_irrelevant_count,
        selection_diagnostics.duplicates_removed_count,
        selection_diagnostics.trimmed_count,
        allocation.token_count_calls,
        allocation.cache_hits,
        allocation.overflow_errors,
        calibration_factor,
        allocation_ms,
        allocation_ms + build_ms,
        [
            message["content"].split(":", 1)[0]
            for message in allocation.messages
            if message.get("role") == "system" and message.get("content") != SYSTEM_PROMPT
        ],
    )
    if return_allocation:
        return history, allocation.messages, allocation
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
    logger = logging.getLogger("personaai.api")

    with runtime_config.acquire_generation() as gen_cfg:
        extra_safety_margin = 0
        allocation: ContextAllocation | None = None
        messages: list[dict] = []

        for attempt in range(MAX_OVERFLOW_RETRIES + 1):
            prepared = _prepare_messages(
                request,
                conversation_id,
                gen_cfg,
                extra_safety_margin=extra_safety_margin,
                return_allocation=True,
            )
            _history, messages, allocation = prepared  # type: ignore[misc]
            try:
                result = chat_ollama(
                    messages,
                    think=request.think,
                    model=gen_cfg.model,
                    num_ctx=gen_cfg.num_ctx,
                    keep_alive=gen_cfg.keep_alive,
                    truncate=False,
                    options={
                        "temperature": gen_cfg.temperature,
                        "num_predict": gen_cfg.num_predict,
                    },
                )
                break
            except PromptTooLongError as overflow_error:
                if attempt >= MAX_OVERFLOW_RETRIES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Prompt still exceeded the context window after "
                            f"{MAX_OVERFLOW_RETRIES} retries: {overflow_error}"
                        ),
                    ) from overflow_error
                extra_safety_margin = _next_overflow_margin(
                    extra_safety_margin,
                    allocation,
                    overflow_error,
                    gen_cfg.num_ctx,
                )
                logger.warning(
                    "chat overflow retry conversation=%s attempt=%d/%d extra_safety_margin=%d error=%s",
                    conversation_id,
                    attempt + 1,
                    MAX_OVERFLOW_RETRIES,
                    extra_safety_margin,
                    overflow_error,
                )
            except requests.RequestException as error:
                raise HTTPException(status_code=502, detail=f"Ollama request failed: {error}")

        answer = result["content"]
        if not answer or not answer.strip():
            raise HTTPException(status_code=502, detail="Ollama returned an empty response")

        if allocation is not None:
            _record_token_calibration(
                gen_cfg.model,
                gen_cfg.num_ctx,
                allocation,
                result.get("metrics"),
                think=request.think,
            )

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
    logger = logging.getLogger("personaai.api")
    generation = runtime_config.acquire_generation()
    gen_cfg = generation.__enter__()
    generation_released = False

    def release_generation() -> None:
        nonlocal generation_released
        if not generation_released:
            generation.__exit__(None, None, None)
            generation_released = True

    first_chunk: str | None = None
    stream_iter = None
    prepared = False
    try:
        extra_safety_margin = 0
        for attempt in range(MAX_OVERFLOW_RETRIES + 1):
            prep_result = await asyncio.to_thread(
                _prepare_messages,
                request,
                conversation_id,
                gen_cfg,
                extra_safety_margin=extra_safety_margin,
                return_allocation=True,
            )
            _history, messages, allocation = prep_result  # type: ignore[misc]
            stream_allocation = allocation
            stream_iter = stream_ollama(
                messages,
                think=request.think,
                model=gen_cfg.model,
                num_ctx=gen_cfg.num_ctx,
                keep_alive=gen_cfg.keep_alive,
                truncate=False,
                options={
                    "temperature": gen_cfg.temperature,
                    "num_predict": gen_cfg.num_predict,
                },
                on_metrics=lambda metrics, alloc=stream_allocation: _record_token_calibration(
                    gen_cfg.model,
                    gen_cfg.num_ctx,
                    alloc,
                    metrics,
                    think=request.think,
                ),
            )
            try:
                first_chunk = await stream_iter.__anext__()
                prepared = True
                break
            except StopAsyncIteration:
                first_chunk = None
                prepared = True
                break
            except PromptTooLongError as overflow_error:
                await stream_iter.aclose()
                stream_iter = None
                if attempt >= MAX_OVERFLOW_RETRIES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Streaming prompt still exceeded the context window after "
                            f"{MAX_OVERFLOW_RETRIES} retries: {overflow_error}"
                        ),
                    ) from overflow_error
                extra_safety_margin = _next_overflow_margin(
                    extra_safety_margin,
                    allocation,
                    overflow_error,
                    gen_cfg.num_ctx,
                )
                logger.warning(
                    "stream overflow retry conversation=%s attempt=%d/%d extra_safety_margin=%d error=%s",
                    conversation_id,
                    attempt + 1,
                    MAX_OVERFLOW_RETRIES,
                    extra_safety_margin,
                    overflow_error,
                )
    finally:
        if not prepared:
            if stream_iter is not None:
                await stream_iter.aclose()
            release_generation()

    async def event_stream():
        try:
            if first_chunk is not None:
                yield first_chunk
            if stream_iter is not None:
                async for chunk in stream_iter:
                    yield chunk
        finally:
            if stream_iter is not None:
                await stream_iter.aclose()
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
            if stream_iter is not None:
                await stream_iter.aclose()
            release_generation()


def _build_archive_json_schema(source_indices: list[int]) -> dict:
    index_schema: dict = {"type": "integer", "enum": source_indices}
    string_array_schema: dict = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "chunks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "topic": {"type": "string"},
                        "summary": {"type": "string"},
                        "importantFacts": string_array_schema,
                        "decisions": string_array_schema,
                        "reasoning": string_array_schema,
                        "constraints": string_array_schema,
                        "unresolvedQuestions": string_array_schema,
                        "sourceStartIndex": index_schema,
                        "sourceEndIndex": index_schema,
                        "status": {"type": "string", "enum": ["current", "superseded"]},
                    },
                    "required": [
                        "topic",
                        "summary",
                        "importantFacts",
                        "decisions",
                        "reasoning",
                        "constraints",
                        "unresolvedQuestions",
                        "sourceStartIndex",
                        "sourceEndIndex",
                        "status",
                    ],
                },
            }
        },
        "required": ["chunks"],
    }


@app.post("/api/memory/archive")
def generate_conversation_archive(request: ArchiveRequest) -> dict:
    """Create validated, topic-oriented archive updates without mutating persisted data."""
    from app.services.ollama_client import chat_ollama

    logger = logging.getLogger("personaai.archive")
    source_indices_list = sorted({message.sourceIndex for message in request.messages})
    source_indices = set(source_indices_list)
    conversation = "\n".join(
        f"[{message.sourceIndex}] {message.role}: {message.content}"
        for message in request.messages
    )
    prompt = (
        "Extract durable knowledge as concise JSON topic chunks. "
        "Separate unrelated topics (at most 3 chunks). "
        "Keep each summary to 1 short sentence and each list to at most 2 concise strings; "
        "use [] when empty. Skip small talk and do not invent details. "
        "Preserve reasons for decisions. "
        f"sourceStartIndex and sourceEndIndex must be integer message IDs from {source_indices_list}. "
        f"Existing topics to reuse/update when applicable: "
        f"{json.dumps(request.existingTopics, ensure_ascii=False)}\n\n"
        f"{conversation}"
    )
    archive_schema = _build_archive_json_schema(source_indices_list)
    started_at = time.perf_counter()

    cfg = runtime_config.acquire_generation()
    with cfg as generation_config:
        try:
            result = chat_ollama(
                [
                    {
                        "role": "system",
                        "content": "You extract accurate, concise conversation memory. Output JSON only.",
                    },
                    {"role": "user", "content": prompt},
                ],
                think=False,
                response_format=archive_schema,
                truncate=False,
                timeout=settings.archive_timeout,
                options={
                    "temperature": 0,
                    "num_ctx": generation_config.num_ctx,
                    "num_predict": min(generation_config.num_predict, 700),
                },
                model=generation_config.model,
                num_ctx=generation_config.num_ctx,
                keep_alive=generation_config.keep_alive,
            )
        except PromptTooLongError as error:
            raise HTTPException(status_code=413, detail=str(error)) from error
        except requests.Timeout as error:
            raise HTTPException(
                status_code=504,
                detail=f"Ollama archive generation timed out after {settings.archive_timeout}s",
            ) from error
        except requests.RequestException as error:
            raise HTTPException(
                status_code=502,
                detail=f"Ollama archive request failed: {error}",
            ) from error

    elapsed_ms = (time.perf_counter() - started_at) * 1000
    metrics = result.get("metrics") or {}
    done_reason = result.get("done_reason")
    if done_reason == "length":
        logger.warning(
            "archive truncated conversation=%s model=%s elapsed_ms=%.1f metrics=%s",
            request.conversationId,
            result.get("model"),
            elapsed_ms,
            metrics,
        )
        raise HTTPException(
            status_code=502,
            detail="Ollama archive output was truncated before completion",
        )

    raw = (result.get("content") or "").strip()
    if not raw:
        raise HTTPException(status_code=502, detail="Ollama returned an empty archive response")
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as error:
        logger.warning(
            "archive invalid json conversation=%s elapsed_ms=%.1f raw_preview=%r",
            request.conversationId,
            elapsed_ms,
            raw[:300],
        )
        raise HTTPException(status_code=502, detail="Ollama returned invalid archive JSON") from error
    chunks = parsed.get("chunks") if isinstance(parsed, dict) else None
    if not isinstance(chunks, list):
        raise HTTPException(status_code=502, detail="Archive output must contain a chunks array")

    validated = []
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

    logger.info(
        "archive generated conversation=%s model=%s elapsed_ms=%.1f prompt_tokens=%s "
        "generated_tokens=%s chunks=%d topics=%s",
        request.conversationId,
        result.get("model"),
        elapsed_ms,
        metrics.get("prompt_tokens"),
        metrics.get("generated_tokens"),
        len(validated),
        [item["topic"] for item in validated],
    )
    return {"conversationId": request.conversationId, "chunks": validated, "metrics": metrics}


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