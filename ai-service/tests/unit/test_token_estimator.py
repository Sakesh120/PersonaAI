from __future__ import annotations

import json
import threading
import unittest
from unittest.mock import patch

from app.services import ollama_client
from app.services.context_manager import ContextBudgetError, ContextManager
from app.services.token_estimator import (
    ApproximateTokenEstimator,
    CalibrationConfig,
    TokenCalibrationTracker,
    TokenEstimatorConfig,
)


class _CustomDropInEstimator:
    """Minimal implementation of the TokenEstimator protocol for decoupling tests."""

    def __init__(self, per_message_tokens: int = 10) -> None:
        self.per_message_tokens = per_message_tokens
        self.calls: list[tuple[int, str | None, bool]] = []

    def estimate(
        self,
        messages: list[dict],
        *,
        model: str | None = None,
        think: bool = False,
    ) -> int:
        self.calls.append((len(messages), model, think))
        return len(messages) * self.per_message_tokens


class ApproximateTokenEstimatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.estimator = ApproximateTokenEstimator()

    def test_is_deterministic_and_makes_no_http_requests(self) -> None:
        messages = [
            {"role": "system", "content": "You are PersonaAI."},
            {"role": "user", "content": "Explain how BPE tokenization handles 12345 and JSON."},
        ]
        with (
            patch.object(ollama_client.requests, "post", side_effect=AssertionError("HTTP POST forbidden")),
            patch.object(ollama_client.requests, "get", side_effect=AssertionError("HTTP GET forbidden")),
            patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("Ollama count forbidden")),
        ):
            first = self.estimator.estimate(messages, model="qwen3.5:9b")
            second = self.estimator.estimate(messages, model="qwen3.5:9b")

        self.assertEqual(first, second)
        self.assertGreater(first, 0)

    def test_empty_list_and_empty_messages(self) -> None:
        self.assertEqual(self.estimator.estimate([]), 0)
        one_empty = self.estimator.estimate([{"role": "user", "content": ""}])
        two_empty = self.estimator.estimate([
            {"role": "system", "content": ""},
            {"role": "user", "content": ""},
        ])
        self.assertGreater(one_empty, 0)
        self.assertGreater(two_empty, one_empty)
        self.assertEqual(self.estimator.estimate_text(""), 0)

    def test_short_ordinary_conversation(self) -> None:
        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hi, how are you today?"},
            {"role": "assistant", "content": "I am doing well! How can I help you?"},
            {"role": "user", "content": "What is the capital of France?"},
        ]
        estimate = self.estimator.estimate(messages, model="qwen3.5:9b")
        # Should comfortably cover ~50-60 realistic ChatML tokens without absurd inflation.
        self.assertGreaterEqual(estimate, 55)
        self.assertLessEqual(estimate, 120)

    def test_long_conversation_history_scales_monotonically(self) -> None:
        base = [{"role": "system", "content": "Follow instructions."}]
        short_hist = base + [
            {"role": "user", "content": "Turn one message with several ordinary words."},
            {"role": "assistant", "content": "Reply one with several ordinary words."},
            {"role": "user", "content": "Final question?"},
        ]
        long_hist = base + [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"Turn {i} discussing architecture, caching, and local inference latency.",
            }
            for i in range(20)
        ] + [{"role": "user", "content": "Final question?"}]

        short_est = self.estimator.estimate(short_hist)
        long_est = self.estimator.estimate(long_hist)
        self.assertGreater(long_est, short_est * 4)

    def test_multiple_system_messages_and_message_boundary_overhead(self) -> None:
        single_msg = [{"role": "system", "content": "Alpha\nBeta\nGamma"}]
        split_msgs = [
            {"role": "system", "content": "Alpha"},
            {"role": "system", "content": "Beta"},
            {"role": "system", "content": "Gamma"},
        ]
        # Splitting content across 3 messages adds framing/role boundary overhead.
        self.assertGreater(
            self.estimator.estimate(split_msgs),
            self.estimator.estimate(single_msg),
        )

    def test_rag_document_chunks(self) -> None:
        rag_chunk = (
            "Document Rag:\n"
            "[Source: architecture.md | Section: Storage]\n"
            "PersonaAI persists conversations in SQLite (personaai.sqlite) owned by the Node API. "
            "Each chat request builds a retrieval query from the current prompt and up to 4 recent turns."
        )
        messages = [
            {"role": "system", "content": "You are PersonaAI."},
            {"role": "system", "content": rag_chunk},
            {"role": "user", "content": "Where are chats stored?"},
        ]
        est = self.estimator.estimate(messages)
        self.assertGreater(est, 75)
        self.assertLess(est, 160)

    def test_code_and_json_estimate_more_densely_than_plain_prose(self) -> None:
        plain = "value alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu"
        json_text = json.dumps({
            "id": 102938,
            "items": [{"k": "a_b_c", "v": 42}, {"k": "x_y_z", "v": 99}],
            "ok": True,
        }, separators=(",", ":"))
        code_text = (
            "def getUserContext(cfg: dict[str, int]) -> list[str]:\n"
            "    return [f'{k}={v}' for k, v in cfg.items() if v >= 10]\n"
        )
        # Compare token-per-character density: JSON/code must be >= plain prose.
        plain_density = self.estimator.estimate_text(plain) / len(plain)
        json_density = self.estimator.estimate_text(json_text) / len(json_text)
        code_density = self.estimator.estimate_text(code_text) / len(code_text)
        self.assertGreater(json_density, plain_density)
        self.assertGreater(code_density, plain_density)

    def test_numbers_and_punctuation_are_conservative(self) -> None:
        digits = "1234567890" * 5  # 50 digits -> Qwen 3.5 emits 50 digit tokens
        est_digits = self.estimator.estimate_text(digits)
        self.assertGreaterEqual(est_digits, 50)

        punct = "{[()]}:;,.'\"!?=+-*/<>|&@#$%^~`\\"
        est_punct = self.estimator.estimate_text(punct)
        self.assertGreaterEqual(est_punct, len(punct) // 2)

    def test_hindi_and_english_mixed_text(self) -> None:
        english = "Hello, today the weather is very nice and sunny."
        hindi = "नमस्ते, आज मौसम बहुत अच्छा और सुहावना है।"
        mixed = "PersonaAI में local context budget को 4096 tokens पर set किया गया है।"

        eng_est = self.estimator.estimate_text(english)
        hin_est = self.estimator.estimate_text(hindi)
        mix_est = self.estimator.estimate_text(mixed)

        # Devanagari must estimate significantly more tokens/char than plain English.
        self.assertGreater(hin_est / len(hindi), eng_est / len(english) * 2.0)
        self.assertGreaterEqual(mix_est, 40)

    def test_emojis_and_special_characters(self) -> None:
        emoji_text = "Great job! 🚀🔥😊👨‍👩‍👧‍👦✨"
        cjk_text = "你好世界，这是一个测试。"
        cyrillic_text = "Привет, как дела сегодня?"
        arabic_text = "مرحبا كيف حالك اليوم"

        self.assertGreaterEqual(self.estimator.estimate_text(emoji_text), 18)
        self.assertGreaterEqual(self.estimator.estimate_text(cjk_text), len(cjk_text))
        self.assertGreater(self.estimator.estimate_text(cyrillic_text), 18)
        self.assertGreater(self.estimator.estimate_text(arabic_text), 16)

    def test_very_long_message(self) -> None:
        long_text = ("Local inference optimization reduces latency significantly. " * 200).strip()
        messages = [
            {"role": "system", "content": "Instructions."},
            {"role": "user", "content": long_text},
        ]
        est = self.estimator.estimate(messages)
        # ~1200 words -> estimate should be safely above word count and reasonable.
        self.assertGreater(est, 1200)
        self.assertLess(est, 3500)

    def test_think_flag_and_non_standard_fields(self) -> None:
        msgs = [
            {"role": "custom_system_role", "name": "planner", "content": "Plan step."},
            {"role": "assistant", "content": "", "tool_calls": [{"name": "calc", "args": {"x": 12}}]},
        ]
        no_think = self.estimator.estimate(msgs, think=False)
        with_think = self.estimator.estimate(msgs, think=True)
        self.assertGreater(with_think, no_think)

    def test_configuration_parameters_take_effect(self) -> None:
        messages = [{"role": "user", "content": "Simple test message for config check."}]
        standard = ApproximateTokenEstimator(TokenEstimatorConfig(conservative_multiplier=1.0))
        stricter = ApproximateTokenEstimator(TokenEstimatorConfig(conservative_multiplier=1.25))
        higher_overhead = ApproximateTokenEstimator(TokenEstimatorConfig(per_message_overhead=20))

        self.assertGreater(stricter.estimate(messages), standard.estimate(messages))
        self.assertGreater(higher_overhead.estimate(messages), standard.estimate(messages))

    def test_non_string_content_is_handled_safely(self) -> None:
        messages = [
            {"role": "user", "content": None},
            {"role": "user", "content": {"key": "value", "count": 1234}},
        ]
        est = self.estimator.estimate(messages)
        self.assertGreater(est, 15)


class ContextManagerWithEstimatorTests(unittest.TestCase):
    def test_context_manager_uses_injected_protocol_estimator(self) -> None:
        custom = _CustomDropInEstimator(per_message_tokens=15)
        manager = ContextManager(safety_margin=5, token_estimator=custom)
        messages = [
            {"role": "system", "content": "System"},
            {"role": "user", "content": "Hello"},
        ]

        allocation = manager.allocate(
            messages,
            num_ctx=128,
            response_reserve=32,
            model="qwen3.5:9b",
            think=True,
        )

        self.assertEqual(allocation.input_tokens, 30)
        self.assertEqual(allocation.available_input_budget, 91)
        self.assertEqual(custom.calls, [(2, "qwen3.5:9b", True)])

    def test_respects_different_context_lengths_and_preserves_reserves(self) -> None:
        estimator = ApproximateTokenEstimator()
        manager = ContextManager(safety_margin=32, token_estimator=estimator)
        history = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"Message {i}: " + ("context detail word " * 25),
            }
            for i in range(16)
        ]
        messages = [
            {"role": "system", "content": "You are PersonaAI, a helpful local AI assistant."},
            {"role": "system", "content": "Document Rag:\n" + ("\n".join(f"Line {i}: data point {i * 100}" for i in range(60)))},
            *history,
            {"role": "user", "content": "Summarize the key points."},
        ]

        for num_ctx in (2048, 4096, 8192, 16384, 32768, 262144):
            response_reserve = 1024
            allocation = manager.allocate(
                messages,
                num_ctx=num_ctx,
                response_reserve=response_reserve,
                model="qwen3.5:9b",
            )
            self.assertEqual(allocation.response_reserve, response_reserve)
            self.assertEqual(allocation.safety_margin, 32)
            self.assertEqual(allocation.input_budget, num_ctx - response_reserve)
            self.assertEqual(allocation.available_input_budget, num_ctx - response_reserve - 32)
            self.assertLessEqual(
                allocation.input_tokens + allocation.response_reserve + allocation.safety_margin,
                num_ctx,
            )
            self.assertEqual(allocation.messages[-1]["content"], "Summarize the key points.")

        alloc_2k = manager.allocate(messages, num_ctx=2048, response_reserve=1024, model="qwen3.5:9b")
        alloc_16k = manager.allocate(messages, num_ctx=16384, response_reserve=1024, model="qwen3.5:9b")
        self.assertGreater(alloc_16k.input_tokens, alloc_2k.input_tokens)
        self.assertEqual(alloc_16k.dropped_history_messages, 0)
        self.assertEqual(alloc_16k.removed_optional_context_messages, 0)

    def test_requires_counter_or_estimator(self) -> None:
        manager = ContextManager()
        with self.assertRaisesRegex(ValueError, "token_counter or token_estimator"):
            manager.allocate(
                [{"role": "user", "content": "hi"}],
                num_ctx=512,
                response_reserve=64,
            )

    def test_mandatory_query_overflow_raises_context_budget_error(self) -> None:
        manager = ContextManager(safety_margin=32, token_estimator=ApproximateTokenEstimator())
        messages = [
            {"role": "system", "content": "System instructions."},
            {"role": "user", "content": "1234567890" * 150},
        ]
        with self.assertRaises(ContextBudgetError):
            manager.allocate(messages, num_ctx=2048, response_reserve=1024, model="qwen3.5:9b")


class TokenCalibrationTrackerTests(unittest.TestCase):
    def test_records_telemetry_fields_and_stats(self) -> None:
        tracker = TokenCalibrationTracker()
        rec = tracker.record(
            model="qwen3.5:9b",
            num_ctx=4096,
            estimated_prompt_tokens=220,
            actual_prompt_tokens=200,
            raw_estimated_prompt_tokens=220,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.model, "qwen3.5:9b")
        self.assertEqual(rec.num_ctx, 4096)
        self.assertEqual(rec.estimated_prompt_tokens, 220)
        self.assertEqual(rec.actual_prompt_tokens, 200)
        self.assertEqual(rec.difference, 20)
        self.assertEqual(rec.error_pct, 10.0)
        self.assertEqual(rec.calibration_factor, 1.0)

        stats = tracker.get_stats("qwen3.5:9b")
        self.assertEqual(stats["sample_count"], 1)
        self.assertEqual(stats["avg_abs_error"], 20.0)
        self.assertEqual(stats["avg_error_pct"], 10.0)
        self.assertEqual(stats["max_overestimation"], 20)
        self.assertEqual(stats["max_underestimation"], 0)
        self.assertEqual(stats["conservative_rate"], 1.0)

    def test_never_drops_factor_below_one_on_overestimation(self) -> None:
        tracker = TokenCalibrationTracker(CalibrationConfig(min_samples=2))
        for _ in range(10):
            tracker.record(
                model="qwen3.5:9b",
                num_ctx=4096,
                estimated_prompt_tokens=500,
                actual_prompt_tokens=250,
                raw_estimated_prompt_tokens=500,
            )
        self.assertEqual(tracker.get_factor("qwen3.5:9b"), 1.0)

    def test_model_specific_isolation(self) -> None:
        tracker = TokenCalibrationTracker(CalibrationConfig(min_samples=3))
        for _ in range(5):
            tracker.record(
                model="model-a",
                num_ctx=4096,
                estimated_prompt_tokens=100,
                actual_prompt_tokens=130,
                raw_estimated_prompt_tokens=100,
            )
        tracker.record(
            model="model-b",
            num_ctx=4096,
            estimated_prompt_tokens=120,
            actual_prompt_tokens=100,
            raw_estimated_prompt_tokens=120,
        )
        self.assertGreater(tracker.get_factor("model-a"), 1.15)
        self.assertEqual(tracker.get_factor("model-b"), 1.0)

    def test_outlier_does_not_distort_calibration_factor(self) -> None:
        tracker = TokenCalibrationTracker(CalibrationConfig(min_samples=3, window_size=10))
        for _ in range(6):
            tracker.record(
                model="qwen3.5:9b",
                num_ctx=4096,
                estimated_prompt_tokens=220,
                actual_prompt_tokens=200,
                raw_estimated_prompt_tokens=220,
            )
        # Single extreme outlier where actual is 3x estimated.
        tracker.record(
            model="qwen3.5:9b",
            num_ctx=4096,
            estimated_prompt_tokens=100,
            actual_prompt_tokens=300,
            raw_estimated_prompt_tokens=100,
        )
        self.assertEqual(tracker.get_factor("qwen3.5:9b"), 1.0)

    def test_consistent_underestimation_converges_and_is_bounded(self) -> None:
        tracker = TokenCalibrationTracker(
            CalibrationConfig(min_samples=3, max_factor=1.35, smoothing=0.5)
        )
        estimator = ApproximateTokenEstimator(calibration=tracker)
        messages = [{"role": "user", "content": "Hello world test prompt."}]
        raw = estimator.estimate_raw(messages)

        # Simulate a model where actual is consistently 1.8x raw (exceeds max_factor).
        for _ in range(12):
            est = estimator.estimate(messages, model="dense-model")
            tracker.record(
                model="dense-model",
                num_ctx=4096,
                estimated_prompt_tokens=est,
                actual_prompt_tokens=int(raw * 1.8),
                raw_estimated_prompt_tokens=raw,
            )

        factor = tracker.get_factor("dense-model")
        self.assertAlmostEqual(factor, 1.35, places=2)
        self.assertLessEqual(factor, 1.35)

    def test_handles_missing_and_invalid_actual_metrics_gracefully(self) -> None:
        tracker = TokenCalibrationTracker()
        for invalid in (None, 0, -5, True, False, "100"):
            result = tracker.record(
                model="qwen3.5:9b",
                num_ctx=4096,
                estimated_prompt_tokens=100,
                actual_prompt_tokens=invalid,  # type: ignore[arg-type]
                raw_estimated_prompt_tokens=100,
            )
            self.assertIsNone(result)
        self.assertEqual(tracker.get_stats("qwen3.5:9b")["sample_count"], 0)
        self.assertEqual(tracker.get_factor("qwen3.5:9b"), 1.0)

    def test_thread_safety_under_concurrent_updates(self) -> None:
        tracker = TokenCalibrationTracker()
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for step in range(25):
                    tracker.record(
                        model="qwen3.5:9b",
                        num_ctx=4096,
                        estimated_prompt_tokens=200 + idx,
                        actual_prompt_tokens=210 + (step % 5),
                        raw_estimated_prompt_tokens=200 + idx,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(tracker.get_stats("qwen3.5:9b")["sample_count"], 150)


if __name__ == "__main__":
    unittest.main()
