from __future__ import annotations

import json
import logging
import math
import re
import threading
import unicodedata
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

logger = logging.getLogger("personaai.token_estimator")


class TokenEstimator(Protocol):
    """Interface for estimating prompt tokens for structured chat messages.

    A local heuristic implementation is used in the normal chat path so context
    allocation never invokes model inference. A real model-specific tokenizer
    can replace it later by implementing this protocol without changing the
    ContextManager allocation logic.
    """

    def estimate(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str | None = None,
        think: bool = False,
    ) -> int:
        """Return a conservative estimated prompt token count."""
        ...


@dataclass(frozen=True)
class TokenEstimatorConfig:
    """Configurable parameters for the conservative local token estimator.

    Defaults are tuned for ChatML-style models (such as Qwen 3.5) with
    byte-level BPE tokenizers where:
    - Digits are typically tokenized individually (1 token per digit).
    - English prose averages ~3.8-4.5 chars/token, while code/identifiers and
      mixed-case acronyms tokenize more densely.
    - Punctuation and JSON structural characters often take 0.5-1.0 tokens each.
    - Non-ASCII scripts (Devanagari, CJK, Cyrillic, Arabic) and emojis encode
      to multi-byte UTF-8 sequences that split into more tokens per character
      than ASCII text.
    - Each chat message carries role/template framing tokens
      (e.g. ``<|im_start|>role\\n...<|im_end|>\\n``).
    """

    # Chat template framing overhead (ChatML / Qwen 3.5 style).
    base_request_overhead: int = 8
    per_message_overhead: int = 6
    think_enabled_overhead: int = 2
    standard_roles: frozenset[str] = frozenset({"system", "user", "assistant", "tool"})

    # ASCII text and structural rates.
    ascii_word_chars_per_token: float = 4.8
    ascii_upper_chars_per_token: float = 3.0
    digit_tokens_per_char: float = 1.0
    punct_tokens_per_char: float = 0.60
    repeated_punct_tokens_per_char: float = 0.50
    newline_tokens: float = 0.70
    single_space_tokens: float = 0.05
    space_run_tokens_per_char: float = 0.35

    # Non-ASCII script rates.
    cjk_tokens_per_char: float = 1.0
    kana_hangul_tokens_per_char: float = 1.3
    devanagari_indic_tokens_per_char: float = 1.4
    arabic_tokens_per_char: float = 1.3
    cyrillic_tokens_per_char: float = 1.2
    other_non_ascii_tokens_per_utf8_byte: float = 0.75
    emoji_tokens_per_char: float = 3.0
    combining_or_format_tokens: float = 0.85

    # Global safety multiplier applied after per-segment estimation.
    conservative_multiplier: float = 1.08


# Matches contiguous spans for single-pass deterministic segmentation.
# Order matters: CRLF/LF/whitespace, digits, ASCII letters, non-ASCII, symbols.
_TOKEN_SEGMENT_RE = re.compile(
    r"(?:\r\n|\r|\n)+"
    r"|[ \t\f\v]+"
    r"|[0-9]+"
    r"|[A-Za-z]+"
    r"|[\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e]+"
    r"|[^\x00-\x7f]+",
    re.UNICODE,
)

# Splits camelCase / PascalCase / acronym boundaries inside an ASCII word.
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")


def _is_cjk_ideograph(code: int) -> bool:
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2A6DF
    )


def _is_kana_or_hangul(code: int) -> bool:
    return (
        0x3040 <= code <= 0x30FF
        or 0x31F0 <= code <= 0x31FF
        or 0xAC00 <= code <= 0xD7AF
        or 0x1100 <= code <= 0x11FF
    )


def _is_indic(code: int) -> bool:
    # Devanagari through Malayalam + Sinhala + Vedic extensions.
    return 0x0900 <= code <= 0x0DFF or 0xA8E0 <= code <= 0xA8FF


def _is_arabic_or_hebrew(code: int) -> bool:
    return 0x0590 <= code <= 0x08FF or 0xFB50 <= code <= 0xFDFF or 0xFE70 <= code <= 0xFEFF


def _is_cyrillic(code: int) -> bool:
    return 0x0400 <= code <= 0x052F


def _stringify_content(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


@dataclass(frozen=True)
class CalibrationConfig:
    """Configuration for bounded, model-specific runtime calibration."""

    window_size: int = 20
    min_samples: int = 3
    percentile: float = 0.75
    min_sample_ratio: float = 0.5
    max_sample_ratio: float = 1.6
    max_factor: float = 1.5
    smoothing: float = 0.5

    def __post_init__(self) -> None:
        if self.window_size < 1:
            raise ValueError("window_size must be at least 1")
        if self.min_samples < 1:
            raise ValueError("min_samples must be at least 1")
        if not 0.0 < self.percentile <= 1.0:
            raise ValueError("percentile must be in (0, 1]")
        if self.min_sample_ratio <= 0 or self.max_sample_ratio < self.min_sample_ratio:
            raise ValueError("invalid sample ratio bounds")
        if self.max_factor < 1.0:
            raise ValueError("max_factor must be >= 1.0")
        if not 0.0 < self.smoothing <= 1.0:
            raise ValueError("smoothing must be in (0, 1]")


@dataclass(frozen=True)
class TokenCalibrationRecord:
    """Telemetry snapshot recorded after a completed generation."""

    model: str
    num_ctx: int
    estimated_prompt_tokens: int
    raw_estimated_prompt_tokens: int
    actual_prompt_tokens: int
    difference: int
    error_pct: float | None
    calibration_factor: float


class _ModelCalibrationState:
    def __init__(self, window_size: int) -> None:
        self.raw_ratios: deque[float] = deque(maxlen=window_size)
        self.factor: float = 1.0
        self.sample_count: int = 0
        self.total_abs_error: int = 0
        self.total_error_pct: float = 0.0
        self.error_pct_samples: int = 0
        self.max_underestimation: int = 0  # max(0, actual - estimated)
        self.max_overestimation: int = 0   # max(0, estimated - actual)
        self.conservative_count: int = 0   # count where estimated >= actual


class TokenCalibrationTracker:
    """Thread-safe, bounded, model-specific calibration and telemetry tracker.

    Key safety invariants:
    - The calibration factor is strictly bounded in ``[1.0, max_factor]``.
      It NEVER drops below ``1.0``, so past overestimation can never expand the
      effective usable input budget.
    - Each sample's raw ratio (``actual / raw_estimated``) is clamped before
      updating the sliding window, so a single unusual prompt cannot distort
      future estimates.
    - Ratios are computed against the *uncalibrated* (raw) estimate to prevent
      feedback oscillation once a factor > 1.0 is active.
    - Missing or invalid actual token counts are ignored gracefully.
    """

    def __init__(self, config: CalibrationConfig | None = None) -> None:
        self._config = config or CalibrationConfig()
        self._lock = threading.Lock()
        self._models: dict[str, _ModelCalibrationState] = {}

    @property
    def config(self) -> CalibrationConfig:
        return self._config

    @staticmethod
    def _normalize_model(model: str | None) -> str:
        if not model or not str(model).strip():
            return "default"
        return str(model).strip().lower()

    def get_factor(self, model: str | None) -> float:
        key = self._normalize_model(model)
        with self._lock:
            state = self._models.get(key)
            return state.factor if state is not None else 1.0

    def record(
        self,
        *,
        model: str,
        num_ctx: int,
        estimated_prompt_tokens: int,
        actual_prompt_tokens: int | None,
        raw_estimated_prompt_tokens: int | None = None,
    ) -> TokenCalibrationRecord | None:
        """Record a completed generation's estimated vs actual prompt token counts.

        Returns the recorded ``TokenCalibrationRecord``, or ``None`` if actual
        prompt tokens are unavailable or invalid.
        """
        if (
            isinstance(actual_prompt_tokens, bool)
            or not isinstance(actual_prompt_tokens, int)
            or actual_prompt_tokens <= 0
        ):
            logger.debug(
                "Skipping token calibration for model=%s: unavailable actual_prompt_tokens=%r",
                model,
                actual_prompt_tokens,
            )
            return None

        if (
            isinstance(estimated_prompt_tokens, bool)
            or not isinstance(estimated_prompt_tokens, int)
            or estimated_prompt_tokens < 0
        ):
            logger.debug(
                "Skipping token calibration for model=%s: invalid estimated_prompt_tokens=%r",
                model,
                estimated_prompt_tokens,
            )
            return None

        raw_est = (
            raw_estimated_prompt_tokens
            if (
                raw_estimated_prompt_tokens is not None
                and not isinstance(raw_estimated_prompt_tokens, bool)
                and isinstance(raw_estimated_prompt_tokens, int)
                and raw_estimated_prompt_tokens > 0
            )
            else max(1, estimated_prompt_tokens)
        )

        difference = estimated_prompt_tokens - actual_prompt_tokens
        error_pct = round((difference / actual_prompt_tokens) * 100.0, 2)
        key = self._normalize_model(model)
        cfg = self._config

        with self._lock:
            state = self._models.get(key)
            if state is None:
                state = _ModelCalibrationState(cfg.window_size)
                self._models[key] = state

            state.sample_count += 1
            state.total_abs_error += abs(difference)
            state.total_error_pct += error_pct
            state.error_pct_samples += 1
            if difference < 0:
                state.max_underestimation = max(state.max_underestimation, -difference)
            else:
                state.conservative_count += 1
                state.max_overestimation = max(state.max_overestimation, difference)

            raw_ratio = actual_prompt_tokens / raw_est
            clamped_ratio = max(cfg.min_sample_ratio, min(cfg.max_sample_ratio, raw_ratio))
            state.raw_ratios.append(clamped_ratio)

            if len(state.raw_ratios) >= cfg.min_samples:
                sorted_ratios = sorted(state.raw_ratios)
                idx = math.ceil(cfg.percentile * len(sorted_ratios)) - 1
                idx = max(0, min(len(sorted_ratios) - 1, idx))
                target_factor = max(1.0, min(cfg.max_factor, sorted_ratios[idx]))
                updated_factor = state.factor + cfg.smoothing * (target_factor - state.factor)
                state.factor = max(1.0, min(cfg.max_factor, round(updated_factor, 4)))

            factor = state.factor

        record = TokenCalibrationRecord(
            model=model,
            num_ctx=num_ctx,
            estimated_prompt_tokens=estimated_prompt_tokens,
            raw_estimated_prompt_tokens=raw_est,
            actual_prompt_tokens=actual_prompt_tokens,
            difference=difference,
            error_pct=error_pct,
            calibration_factor=factor,
        )
        log_fn = logger.warning if difference < 0 else logger.info
        log_fn(
            "token_calibration model=%s num_ctx=%d estimated=%d raw_estimated=%d actual=%d "
            "diff=%+d error_pct=%+.2f%% calibration_factor=%.4f",
            record.model,
            record.num_ctx,
            record.estimated_prompt_tokens,
            record.raw_estimated_prompt_tokens,
            record.actual_prompt_tokens,
            record.difference,
            record.error_pct if record.error_pct is not None else 0.0,
            record.calibration_factor,
        )
        return record

    def get_stats(self, model: str | None = None) -> dict[str, Any]:
        """Return aggregate telemetry statistics for one model or all models."""
        with self._lock:
            if model is not None:
                key = self._normalize_model(model)
                state = self._models.get(key)
                if state is None:
                    return {
                        "model": key,
                        "sample_count": 0,
                        "calibration_factor": 1.0,
                        "avg_abs_error": 0.0,
                        "avg_error_pct": 0.0,
                        "max_underestimation": 0,
                        "max_overestimation": 0,
                        "conservative_rate": None,
                    }
                return self._state_to_dict(key, state)

            return {
                key: self._state_to_dict(key, state)
                for key, state in self._models.items()
            }

    @staticmethod
    def _state_to_dict(key: str, state: _ModelCalibrationState) -> dict[str, Any]:
        count = state.sample_count
        return {
            "model": key,
            "sample_count": count,
            "calibration_factor": state.factor,
            "avg_abs_error": round(state.total_abs_error / count, 2) if count else 0.0,
            "avg_error_pct": (
                round(state.total_error_pct / state.error_pct_samples, 2)
                if state.error_pct_samples
                else 0.0
            ),
            "max_underestimation": state.max_underestimation,
            "max_overestimation": state.max_overestimation,
            "conservative_rate": round(state.conservative_count / count, 4) if count else None,
        }


class ApproximateTokenEstimator:
    """Fast, deterministic, zero-dependency local token estimator.

    Uses script- and category-aware segmentation over structured chat messages
    to produce a conservative upper-leaning estimate without calling Ollama or
    loading an external tokenizer model.
    """

    def __init__(
        self,
        config: TokenEstimatorConfig | None = None,
        calibration: TokenCalibrationTracker | None = None,
    ) -> None:
        self._config = config or TokenEstimatorConfig()
        self._calibration = calibration

    @property
    def config(self) -> TokenEstimatorConfig:
        return self._config

    @property
    def calibration(self) -> TokenCalibrationTracker | None:
        return self._calibration

    def estimate_raw(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        think: bool = False,
    ) -> int:
        """Estimate tokens using only static heuristics (no runtime calibration)."""
        if not messages:
            return 0

        cfg = self._config
        total = float(cfg.base_request_overhead)
        if think:
            total += cfg.think_enabled_overhead

        for message in messages:
            total += self._estimate_message_raw(message)

        return math.ceil(total * cfg.conservative_multiplier)

    def estimate(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str | None = None,
        think: bool = False,
    ) -> int:
        """Estimate tokens for structured chat messages, applying bounded calibration."""
        raw = self.estimate_raw(messages, think=think)
        if raw == 0 or self._calibration is None:
            return raw

        factor = self._calibration.get_factor(model)
        # Safety invariant: never allow calibration to decrease the estimate below raw.
        effective_factor = max(1.0, factor)
        return math.ceil(raw * effective_factor)

    def estimate_text(self, text: str) -> int:
        """Estimate tokens for a plain text string (without chat framing overhead)."""
        if not text:
            return 0
        raw = self._estimate_text_raw(text)
        return math.ceil(raw * self._config.conservative_multiplier)

    def _estimate_message_raw(self, message: Mapping[str, Any]) -> float:
        cfg = self._config
        total = float(cfg.per_message_overhead)

        role = str(message.get("role", "")).strip().lower()
        if role and role not in cfg.standard_roles:
            total += self._estimate_text_raw(role)

        name = message.get("name")
        if isinstance(name, str) and name.strip():
            total += 1.0 + self._estimate_text_raw(name.strip())

        content = _stringify_content(message.get("content"))
        if content:
            total += self._estimate_text_raw(content)

        tool_calls = message.get("tool_calls")
        if tool_calls:
            total += 2.0 + self._estimate_text_raw(_stringify_content(tool_calls))

        return total

    def _estimate_text_raw(self, text: str) -> float:
        cfg = self._config
        total = 0.0

        for match in _TOKEN_SEGMENT_RE.finditer(text):
            segment = match.group(0)
            first = segment[0]

            if first in ("\n", "\r"):
                normalized = segment.replace("\r\n", "\n").replace("\r", "\n")
                total += len(normalized) * cfg.newline_tokens
            elif first in (" ", "\t", "\f", "\v"):
                length = len(segment)
                if length == 1 and first == " ":
                    total += cfg.single_space_tokens
                else:
                    total += length * cfg.space_run_tokens_per_char
            elif "0" <= first <= "9":
                total += len(segment) * cfg.digit_tokens_per_char
            elif ("A" <= first <= "Z") or ("a" <= first <= "z"):
                total += self._estimate_ascii_word(segment)
            elif ord(first) < 0x80:
                total += self._estimate_punctuation(segment)
            else:
                total += self._estimate_non_ascii(segment)

        return total

    def _estimate_ascii_word(self, word: str) -> float:
        cfg = self._config
        parts = _CAMEL_SPLIT_RE.findall(word)
        if not parts:
            return max(1.0, len(word) / cfg.ascii_word_chars_per_token)

        subtotal = 0.0
        for part in parts:
            if len(part) > 3 and part.isupper():
                subtotal += max(1.0, len(part) / cfg.ascii_upper_chars_per_token)
            else:
                subtotal += max(1.0, len(part) / cfg.ascii_word_chars_per_token)
        return subtotal

    def _estimate_punctuation(self, segment: str) -> float:
        cfg = self._config
        if len(segment) >= 3 and len(set(segment)) == 1:
            return max(1.0, len(segment) * cfg.repeated_punct_tokens_per_char)
        return len(segment) * cfg.punct_tokens_per_char

    def _estimate_non_ascii(self, segment: str) -> float:
        cfg = self._config
        subtotal = 0.0
        for ch in segment:
            code = ord(ch)
            if code > 0xFFFF:
                subtotal += cfg.emoji_tokens_per_char
            elif _is_cjk_ideograph(code):
                subtotal += cfg.cjk_tokens_per_char
            elif _is_kana_or_hangul(code):
                subtotal += cfg.kana_hangul_tokens_per_char
            elif _is_indic(code):
                subtotal += cfg.devanagari_indic_tokens_per_char
            elif _is_arabic_or_hebrew(code):
                subtotal += cfg.arabic_tokens_per_char
            elif _is_cyrillic(code):
                subtotal += cfg.cyrillic_tokens_per_char
            else:
                category = unicodedata.category(ch)
                if category in ("Cf", "Mn", "Me"):
                    subtotal += cfg.combining_or_format_tokens
                elif category == "So":
                    subtotal += cfg.emoji_tokens_per_char
                else:
                    utf8_len = len(ch.encode("utf-8"))
                    subtotal += max(1.0, utf8_len * cfg.other_non_ascii_tokens_per_utf8_byte)
        return subtotal


# Shared default instances for the AI service process.
token_calibration_tracker = TokenCalibrationTracker()
default_token_estimator = ApproximateTokenEstimator(calibration=token_calibration_tracker)
