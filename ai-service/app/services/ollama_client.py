from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import requests

from app.config.settings import settings
from app.services.context_manager import PromptTooLongError
from app.services.runtime_config import runtime_config

logger = logging.getLogger("personaai.ollama")

BASE_URL = settings.ollama_base_url.rstrip("/")
OLLAMA_CHAT_URL = f"{BASE_URL}/api/chat"
OLLAMA_GENERATE_URL = f"{BASE_URL}/api/generate"
OLLAMA_TAGS_URL = f"{BASE_URL}/api/tags"
OLLAMA_SHOW_URL = f"{BASE_URL}/api/show"
OLLAMA_PS_URL = f"{BASE_URL}/api/ps"
OLLAMA_PULL_URL = f"{BASE_URL}/api/pull"
OLLAMA_EMBED_URL = f"{BASE_URL}/api/embed"

SYSTEM_PROMPT = "You are PersonaAI, a helpful local AI assistant. Answer clearly and concisely."

# Fast-mode defaults (kept for backwards compatibility with existing callers/tests).
FAST_OPTIONS = {
    "temperature": settings.temperature,
    "num_predict": 1024,  # cap on generated tokens; raise it if replies get cut off
}
KEEP_ALIVE = "30m"  # keep the model loaded between messages

# Lightweight cache for /api/show keyed by (model_name, digest/modified_at)
_show_cache_lock = threading.Lock()
_show_cache: dict[tuple[str, str], dict[str, Any]] = {}


def check_ollama() -> dict:
    try:
        response = requests.get(OLLAMA_TAGS_URL, timeout=5)
        response.raise_for_status()
        data = response.json()
        models = [model.get("name") for model in data.get("models", [])]
        return {"available": True, "models": models}
    except requests.RequestException as error:
        return {"available": False, "message": str(error)}


def list_installed_models(*, timeout: float = 5.0) -> list[dict[str, Any]]:
    """Return raw model entries from Ollama /api/tags (includes exact file size & details)."""
    response = requests.get(OLLAMA_TAGS_URL, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    models = data.get("models")
    return models if isinstance(models, list) else []


def get_loaded_models(*, timeout: float = 5.0) -> list[dict[str, Any]]:
    """Return currently loaded models from Ollama /api/ps (size, size_vram, context_length)."""
    response = requests.get(OLLAMA_PS_URL, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    models = data.get("models")
    return models if isinstance(models, list) else []


def get_model_details(
    model_name: str,
    *,
    cache_version: str = "",
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Fetch /api/show metadata for a model, cached by (name, digest/modified_at)."""
    cache_key = (model_name.strip().lower(), cache_version)
    with _show_cache_lock:
        cached = _show_cache.get(cache_key)
        if cached is not None:
            return cached

    response = requests.post(
        OLLAMA_SHOW_URL,
        json={"model": model_name},
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    with _show_cache_lock:
        _show_cache[cache_key] = data
    return data


def clear_model_details_cache() -> None:
    with _show_cache_lock:
        _show_cache.clear()


def unload_model(model_name: str, *, timeout: float = 15.0) -> bool:
    """Request Ollama to unload a model from memory (keep_alive=0)."""
    response = requests.post(
        OLLAMA_GENERATE_URL,
        json={"model": model_name, "prompt": "", "stream": False, "keep_alive": 0},
        timeout=timeout,
    )
    response.raise_for_status()
    return True


async def stream_pull_model(model_name: str, *, timeout: float = 3600.0) -> AsyncIterator[str]:
    """Stream NDJSON progress lines from Ollama /api/pull for an explicitly requested model."""
    payload = {"model": model_name, "stream": True}
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", OLLAMA_PULL_URL, json=payload) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line:
                    continue
                yield line + "\n"


def _extract_metrics(data: dict, wall_seconds: float) -> dict:
    """Ollama reports durations in nanoseconds."""
    ns = 1_000_000_000
    eval_count = data.get("eval_count", 0)
    eval_duration = data.get("eval_duration", 0)
    return {
        "wall_seconds": round(wall_seconds, 2),
        "total_seconds": round(data.get("total_duration", 0) / ns, 2),
        "load_seconds": round(data.get("load_duration", 0) / ns, 2),
        "prompt_tokens": data.get("prompt_eval_count", 0),
        "generated_tokens": eval_count,
        "tokens_per_second": round(eval_count / (eval_duration / ns), 1) if eval_duration else None,
    }


_CONTEXT_OVERFLOW_PATTERNS = (
    re.compile(r"exceeds\s+(?:the\s+)?available\s+context\s+(?:size|window|length)", re.IGNORECASE),
    re.compile(r"exceeds?\s+(?:the\s+)?(?:maximum\s+)?context\s+(?:length|size|window)", re.IGNORECASE),
    re.compile(r"maximum\s+context\s+(?:length|size|window)", re.IGNORECASE),
    re.compile(r"context\s+(?:length|size|window)\s+(?:exceeded|overflow|too\s+small)", re.IGNORECASE),
    re.compile(r"prompt\s+(?:is\s+)?too\s+(?:long|large)", re.IGNORECASE),
    re.compile(r"input\s+(?:length|is\s+too\s+long)\s+exceeds", re.IGNORECASE),
    re.compile(r"input\s+exceeds\s+(?:the\s+)?context", re.IGNORECASE),
    re.compile(r"too\s+many\s+tokens", re.IGNORECASE),
    re.compile(r"n_ctx.*(?:exceed|too\s+small|smaller)", re.IGNORECASE),
)
_REQUEST_TOKENS_RE = re.compile(
    r"request\s*\(\s*(\d+)\s*tokens?\s*\)\s*exceeds\s*(?:the\s*)?available\s*context\s*(?:size|window|length)\s*\(\s*(\d+)\s*tokens?\s*\)",
    re.IGNORECASE,
)


def parse_context_overflow_details(detail: str) -> tuple[int | None, int | None]:
    match = _REQUEST_TOKENS_RE.search(detail or "")
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def is_context_overflow_error(detail: str, status_code: int | None = None) -> bool:
    if not detail:
        return False
    if isinstance(status_code, int) and status_code not in {400, 413, 422, 500}:
        return False
    normalized = detail
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
            normalized = parsed["error"]
    except (json.JSONDecodeError, TypeError):
        pass
    return any(pattern.search(normalized) for pattern in _CONTEXT_OVERFLOW_PATTERNS)


def _raise_if_context_overflow(detail: str, status_code: int | None, cause: Exception | None = None) -> None:
    if is_context_overflow_error(detail, status_code):
        prompt_tokens, context_limit = parse_context_overflow_details(detail)
        message = (
            f"Ollama rejected prompt exceeding context window "
            f"(prompt_tokens={prompt_tokens}, context_limit={context_limit})."
            if prompt_tokens is not None and context_limit is not None
            else "Ollama rejected a prompt exceeding its configured context window."
        )
        error = PromptTooLongError(
            message,
            prompt_tokens=prompt_tokens,
            context_limit=context_limit,
        )
        if cause is not None:
            raise error from cause
        raise error


def count_prompt_tokens(
    messages: list[dict],
    *,
    model: str,
    num_ctx: int,
    think: bool = False,
    keep_alive: str | None = None,
) -> int:
    """Count a chat prompt using Ollama's own tokenizer via a 1-token preflight call.

    Retained strictly for offline testing, diagnostics, and estimator comparison.
    The normal chat path uses the local ApproximateTokenEstimator instead.
    """
    cfg = runtime_config.snapshot()
    response = requests.post(
        OLLAMA_CHAT_URL,
        json={
            "model": model,
            "messages": messages,
            "think": think,
            "stream": False,
            "truncate": False,
            "keep_alive": keep_alive or cfg.keep_alive or KEEP_ALIVE,
            "options": {
                "temperature": 0,
                "num_ctx": num_ctx,
                "num_predict": 1,
            },
        },
        timeout=settings.timeout,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError as error:
        status_code = getattr(response, "status_code", None)
        _raise_if_context_overflow(response.text, status_code, error)
        raise

    data = response.json()
    prompt_tokens = data.get("prompt_eval_count")
    if isinstance(prompt_tokens, bool) or not isinstance(prompt_tokens, int) or prompt_tokens < 0:
        raise ValueError("Ollama did not return a valid prompt_eval_count")
    return prompt_tokens


def embed_texts(texts: list[str], *, timeout: float = 30.0) -> list[list[float]]:
    if not texts or any(not isinstance(text, str) or not text.strip() for text in texts):
        raise ValueError("texts must contain non-empty strings")
    response = requests.post(
        OLLAMA_EMBED_URL,
        json={"model": settings.ollama_embedding_model, "input": texts},
        timeout=timeout,
    )
    response.raise_for_status()
    embeddings = response.json().get("embeddings")
    if (
        not isinstance(embeddings, list)
        or len(embeddings) != len(texts)
        or any(
            not isinstance(vector, list)
            or not vector
            or any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in vector)
            for vector in embeddings
        )
    ):
        raise ValueError("Ollama returned invalid embeddings")
    return [[float(value) for value in vector] for vector in embeddings]


def _resolve_options(
    options: dict | None,
    *,
    num_ctx: int | None,
    temperature: float | None,
    num_predict: int | None,
) -> dict:
    resolved = dict(options or FAST_OPTIONS)
    if temperature is not None:
        resolved["temperature"] = temperature
    if num_predict is not None:
        resolved["num_predict"] = num_predict
    if num_ctx is not None:
        resolved["num_ctx"] = num_ctx
    return resolved


def chat_ollama(
    messages: list[dict],
    *,
    think: bool = False,
    options: dict | None = None,
    model: str | None = None,
    num_ctx: int | None = None,
    keep_alive: str | None = None,
    response_format: str | dict | None = None,
    truncate: bool | None = None,
    timeout: float | None = None,
) -> dict:
    """Send a full messages[] list to Ollama /api/chat.

    Returns {"content": str, "metrics": dict}.
    """
    cfg = runtime_config.snapshot()
    resolved_model = model or cfg.model
    resolved_options = _resolve_options(
        options,
        num_ctx=num_ctx if num_ctx is not None else cfg.num_ctx,
        temperature=cfg.temperature if options is None else None,
        num_predict=cfg.num_predict if options is None else None,
    )
    payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": messages,
        "think": think,          # top-level field, not inside options
        "stream": False,
        "keep_alive": keep_alive or cfg.keep_alive or KEEP_ALIVE,
        "options": resolved_options,
    }
    if response_format is not None:
        payload["format"] = response_format
    if truncate is not None:
        payload["truncate"] = truncate

    start = time.perf_counter()
    response = requests.post(OLLAMA_CHAT_URL, json=payload, timeout=timeout or settings.timeout)
    try:
        response.raise_for_status()
    except requests.HTTPError as error:
        status_code = getattr(response, "status_code", None)
        _raise_if_context_overflow(response.text, status_code, error)
        raise
    wall = time.perf_counter() - start

    data = response.json()
    metrics = _extract_metrics(data, wall)
    logger.info("ollama model=%s num_ctx=%s think=%s metrics=%s", resolved_model, resolved_options.get("num_ctx"), think, metrics)

    return {
        "content": data["message"]["content"],
        "metrics": metrics,
        "model": resolved_model,
        "done_reason": data.get("done_reason"),
    }


def ask_ollama(message: str, *, model: str | None = None, num_ctx: int | None = None) -> str:
    cfg = runtime_config.snapshot()
    resolved_model = model or cfg.model
    payload = {
        "model": resolved_model,
        "prompt": message,
        "think": False,
        "stream": False,
        "options": {
            "temperature": cfg.temperature,
            "num_ctx": num_ctx if num_ctx is not None else cfg.num_ctx,
        },
    }

    response = requests.post(
        OLLAMA_GENERATE_URL,
        json=payload,
        timeout=settings.timeout
    )

    response.raise_for_status()

    data = response.json()

    return data["response"]


async def stream_ollama(
    messages: list[dict],
    *,
    think: bool = False,
    options: dict | None = None,
    model: str | None = None,
    num_ctx: int | None = None,
    keep_alive: str | None = None,
    truncate: bool | None = None,
    on_metrics: Callable[[dict], None] | None = None,
) -> AsyncIterator[str]:
    cfg = runtime_config.snapshot()
    resolved_model = model or cfg.model
    resolved_options = _resolve_options(
        options,
        num_ctx=num_ctx if num_ctx is not None else cfg.num_ctx,
        temperature=cfg.temperature if options is None else None,
        num_predict=cfg.num_predict if options is None else None,
    )
    payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": messages,
        "think": think,
        "stream": True,
        "keep_alive": keep_alive or cfg.keep_alive or KEEP_ALIVE,
        "options": resolved_options,
    }
    if truncate is not None:
        payload["truncate"] = truncate

    async with httpx.AsyncClient(timeout=settings.timeout) as client:
        async with client.stream("POST", OLLAMA_CHAT_URL, json=payload) as response:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as error:
                body_bytes = await response.aread()
                body_text = body_bytes.decode("utf-8", errors="replace")
                _raise_if_context_overflow(body_text, response.status_code, error)
                raise

            saw_done = False
            async for line in response.aiter_lines():
                if not line:
                    continue

                data = json.loads(line)
                if data.get("error"):
                    error_text = str(data["error"])
                    _raise_if_context_overflow(error_text, None)
                    raise RuntimeError(f"Ollama stream error: {error_text}")
                text = data.get("message", {}).get("content", "")
                if text:
                    yield text

                if data.get("done"):
                    saw_done = True
                    metrics = _extract_metrics(data, 0)
                    logger.info("ollama stream model=%s num_ctx=%s metrics=%s", resolved_model, resolved_options.get("num_ctx"), metrics)
                    if on_metrics is not None:
                        try:
                            on_metrics(metrics)
                        except Exception:
                            logger.exception("on_metrics callback failed for stream model=%s", resolved_model)

            if not saw_done:
                raise RuntimeError("Ollama stream ended before completion")
