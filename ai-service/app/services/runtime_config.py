from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from app.config.settings import settings
from app.services.reserve_policy import (
    DEFAULT_MULTITASKING_PROFILE,
    normalize_multitasking_profile,
)

DEFAULT_OLLAMA_MODEL = "qwen3.5:9b"
DEFAULT_NUM_CTX = 4096
DEFAULT_KEEP_ALIVE = "30m"
DEFAULT_NUM_PREDICT = 1024


@dataclass(frozen=True)
class GenerationConfig:
    """Immutable snapshot captured at the start of each generation request."""

    model: str
    num_ctx: int
    temperature: float
    num_predict: int
    keep_alive: str
    context_profile: str = "balanced"
    multitasking_profile: str = DEFAULT_MULTITASKING_PROFILE


class RuntimeConfigManager:
    """Single authoritative in-process runtime config with safe boundary switching.

    Updating model/num_ctx never interrupts active streaming responses: in-flight
    requests retain the immutable GenerationConfig snapshot acquired when they began.
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        num_ctx: int | None = None,
        temperature: float | None = None,
        num_predict: int = DEFAULT_NUM_PREDICT,
        keep_alive: str = DEFAULT_KEEP_ALIVE,
        context_profile: str = "balanced",
        multitasking_profile: str = DEFAULT_MULTITASKING_PROFILE,
    ) -> None:
        self._lock = threading.Lock()
        self._model = (model or settings.ollama_model or DEFAULT_OLLAMA_MODEL).strip()
        self._num_ctx = int(num_ctx if num_ctx is not None else settings.ollama_num_ctx)
        self._temperature = float(temperature if temperature is not None else settings.temperature)
        self._num_predict = int(num_predict)
        self._keep_alive = keep_alive
        self._context_profile = context_profile
        self._multitasking_profile = normalize_multitasking_profile(multitasking_profile)
        self._active_generations = 0
        self._source = "env_default"
        self._last_warning: str | None = None

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return {
                "model": self._model,
                "num_ctx": self._num_ctx,
                "temperature": self._temperature,
                "num_predict": self._num_predict,
                "keep_alive": self._keep_alive,
                "context_profile": self._context_profile,
                "multitasking_profile": self._multitasking_profile,
                "active_generations": self._active_generations,
                "source": self._source,
                "last_warning": self._last_warning,
            }

    def snapshot(self) -> GenerationConfig:
        with self._lock:
            return GenerationConfig(
                model=self._model,
                num_ctx=self._num_ctx,
                temperature=self._temperature,
                num_predict=self._num_predict,
                keep_alive=self._keep_alive,
                context_profile=self._context_profile,
                multitasking_profile=self._multitasking_profile,
            )

    @contextmanager
    def acquire_generation(self) -> Iterator[GenerationConfig]:
        with self._lock:
            self._active_generations += 1
            cfg = GenerationConfig(
                model=self._model,
                num_ctx=self._num_ctx,
                temperature=self._temperature,
                num_predict=self._num_predict,
                keep_alive=self._keep_alive,
                context_profile=self._context_profile,
                multitasking_profile=self._multitasking_profile,
            )
        try:
            yield cfg
        finally:
            with self._lock:
                self._active_generations = max(0, self._active_generations - 1)

    def update(
        self,
        *,
        model: str | None = None,
        num_ctx: int | None = None,
        temperature: float | None = None,
        num_predict: int | None = None,
        keep_alive: str | None = None,
        context_profile: str | None = None,
        multitasking_profile: str | None = None,
        source: str = "user",
        warning: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if model is not None:
                cleaned = model.strip()
                if not cleaned:
                    raise ValueError("model must be a non-empty string")
                self._model = cleaned
            if num_ctx is not None:
                parsed_ctx = int(num_ctx)
                if parsed_ctx < 512 or parsed_ctx > 262144:
                    raise ValueError("num_ctx must be between 512 and 262144")
                self._num_ctx = parsed_ctx
            if temperature is not None:
                self._temperature = float(temperature)
            if num_predict is not None:
                self._num_predict = int(num_predict)
            if keep_alive is not None:
                self._keep_alive = keep_alive
            if context_profile is not None:
                self._context_profile = context_profile
            if multitasking_profile is not None:
                self._multitasking_profile = normalize_multitasking_profile(multitasking_profile)
            self._source = source
            self._last_warning = warning
            active = self._active_generations
            return {
                "model": self._model,
                "num_ctx": self._num_ctx,
                "temperature": self._temperature,
                "num_predict": self._num_predict,
                "keep_alive": self._keep_alive,
                "context_profile": self._context_profile,
                "multitasking_profile": self._multitasking_profile,
                "active_generations": active,
                "applied_immediately": active == 0,
                "pending_active_generations": active,
                "source": self._source,
                "last_warning": self._last_warning,
            }


runtime_config = RuntimeConfigManager()
