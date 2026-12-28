from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main
from app.services import ollama_client
from app.services.runtime_config import runtime_config
from app.services.token_estimator import TokenCalibrationTracker


class ContextManagerIntegrationTests(unittest.TestCase):
    def test_regular_chat_uses_local_estimator_without_calling_ollama_preflight(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-regular",
            message="current query",
            context={"source": "optional context"},
            messages=[],
        )

        def fake_estimate(messages: list[dict], **_kwargs: object) -> int:
            return 4000 if any(message["content"].startswith("Source:") for message in messages) else 10

        with (
            patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight count forbidden")),
            patch.object(main.token_estimator, "estimate", side_effect=fake_estimate),
            patch.object(main, "token_calibration", TokenCalibrationTracker()),
            patch.object(
                main,
                "chat_ollama",
                return_value={"content": "answer", "metrics": {"prompt_tokens": 12}},
            ) as chat_ollama,
        ):
            response = main.chat(request)

        sent_messages = chat_ollama.call_args.args[0]
        self.assertEqual(response.response, "answer")
        self.assertEqual(sent_messages[-1], {"role": "user", "content": "current query"})
        self.assertFalse(any(message["content"].startswith("Source:") for message in sent_messages))

    def test_regular_chat_uses_generation_snapshot_when_runtime_config_changes(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-snapshot",
            message="current query",
            messages=[],
        )
        original = runtime_config.snapshot()
        observed_estimate: dict[str, object] = {}

        def fake_estimate(_messages: list[dict], **kwargs: object) -> int:
            observed_estimate.update(kwargs)
            runtime_config.update(
                model="updated-model",
                num_ctx=2048,
                temperature=0.9,
                num_predict=32,
                keep_alive="1m",
            )
            return 10

        try:
            with (
                patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight count forbidden")),
                patch.object(main.token_estimator, "estimate", side_effect=fake_estimate),
                patch.object(
                    main,
                    "chat_ollama",
                    return_value={"content": "answer", "metrics": {}},
                ) as chat_ollama,
                patch.object(main.context_manager, "allocate", wraps=main.context_manager.allocate) as allocate,
            ):
                main.chat(request)

            self.assertEqual(observed_estimate["model"], original.model)
            self.assertEqual(allocate.call_args.kwargs["num_ctx"], original.num_ctx)
            self.assertEqual(allocate.call_args.kwargs["response_reserve"], original.num_predict)
            self.assertEqual(allocate.call_args.kwargs["model"], original.model)
            self.assertEqual(chat_ollama.call_args.kwargs["model"], original.model)
            self.assertEqual(chat_ollama.call_args.kwargs["num_ctx"], original.num_ctx)
            self.assertEqual(chat_ollama.call_args.kwargs["keep_alive"], original.keep_alive)
            self.assertEqual(
                chat_ollama.call_args.kwargs["options"],
                {"temperature": original.temperature, "num_predict": original.num_predict},
            )
        finally:
            runtime_config.update(
                model=original.model,
                num_ctx=original.num_ctx,
                temperature=original.temperature,
                num_predict=original.num_predict,
                keep_alive=original.keep_alive,
                context_profile=original.context_profile,
                multitasking_profile=original.multitasking_profile,
                source="test_restore",
            )

    def test_streaming_chat_uses_local_estimator_and_records_calibration(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-stream",
            message="current query",
            context={"source": "optional context"},
            messages=[],
        )
        observed: dict[str, object] = {}
        tracker = TokenCalibrationTracker()

        def fake_estimate(messages: list[dict], **_kwargs: object) -> int:
            return 4000 if any(message["content"].startswith("Source:") for message in messages) else 25

        async def fake_stream(messages: list[dict], **kwargs: object):
            observed["messages"] = messages
            yield "answer"
            on_metrics = kwargs.get("on_metrics")
            if callable(on_metrics):
                on_metrics({"prompt_tokens": 22})

        async def run() -> list[str]:
            with (
                patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight count forbidden")),
                patch.object(main.token_estimator, "estimate", side_effect=fake_estimate),
                patch.object(main, "token_calibration", tracker),
                patch.object(main, "stream_ollama", new=fake_stream),
            ):
                response = await main.chat_stream(request)
                return [chunk async for chunk in response.body_iterator]

        chunks = asyncio.run(run())
        sent_messages = observed["messages"]
        self.assertEqual(chunks, ["answer"])
        self.assertEqual(sent_messages[-1], {"role": "user", "content": "current query"})
        self.assertFalse(any(message["content"].startswith("Source:") for message in sent_messages))
        stats = tracker.get_stats(runtime_config.snapshot().model)
        self.assertEqual(stats["sample_count"], 1)

    def test_regular_chat_records_calibration_from_actual_prompt_tokens(self) -> None:
        tracker = TokenCalibrationTracker()
        request = main.ChatRequest(
            conversationId="ctx-calibration",
            message="Hello PersonaAI, give me a concise summary.",
            messages=[],
        )

        with (
            patch.object(main, "token_calibration", tracker),
            patch.object(
                main,
                "chat_ollama",
                return_value={"content": "ok", "metrics": {"prompt_tokens": 35}},
            ),
        ):
            main.chat(request)

        stats = tracker.get_stats(runtime_config.snapshot().model)
        self.assertEqual(stats["sample_count"], 1)
        self.assertEqual(stats["calibration_factor"], 1.0)

    def test_regular_chat_retries_after_generation_overflow_error(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-overflow-retry",
            message="current query",
            context={"source": "line 1\nline 2\nline 3"},
            messages=[],
        )
        attempts = {"chat": 0}

        def fake_estimate(messages: list[dict], **_kwargs: object) -> int:
            # Pretend it barely fits under initial margin, forcing late overflow on first send.
            return 3000 if any(m["content"].startswith("Source:") for m in messages) else 15

        def fake_chat(messages: list[dict], **_kwargs: object) -> dict:
            attempts["chat"] += 1
            if attempts["chat"] == 1:
                raise main.PromptTooLongError(
                    "request (3100 tokens) exceeds the available context size (4096 tokens)",
                    prompt_tokens=3100,
                    context_limit=4096,
                )
            return {"content": "recovered answer", "metrics": {}}

        with (
            patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight count forbidden")),
            patch.object(main.token_estimator, "estimate", side_effect=fake_estimate),
            patch.object(main, "chat_ollama", side_effect=fake_chat) as chat_mock,
        ):
            response = main.chat(request)

        self.assertEqual(response.response, "recovered answer")
        self.assertEqual(attempts["chat"], 2)
        sent_messages = chat_mock.call_args.args[0]
        self.assertEqual(sent_messages[-1], {"role": "user", "content": "current query"})
        self.assertFalse(any(m["content"].startswith("Source:") for m in sent_messages))

    def test_regular_chat_stops_after_bounded_overflow_retries(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-repeat-overflow",
            message="current query",
            messages=[],
        )

        with (
            patch.object(main.token_estimator, "estimate", return_value=10),
            patch.object(
                main,
                "chat_ollama",
                side_effect=main.PromptTooLongError("still too long"),
            ) as chat_mock,
        ):
            with self.assertRaises(main.HTTPException) as ctx:
                main.chat(request)

        self.assertEqual(ctx.exception.status_code, 413)
        self.assertEqual(chat_mock.call_count, main.MAX_OVERFLOW_RETRIES + 1)

    def test_regular_chat_preserves_unrelated_ollama_error_as_502(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-unrelated-err",
            message="current query",
            messages=[],
        )

        with (
            patch.object(main.token_estimator, "estimate", return_value=10),
            patch.object(
                main,
                "chat_ollama",
                side_effect=main.requests.HTTPError("model not found"),
            ),
        ):
            with self.assertRaises(main.HTTPException) as ctx:
                main.chat(request)

        self.assertEqual(ctx.exception.status_code, 502)

    def test_streaming_chat_retries_after_initial_overflow_error(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-stream-overflow",
            message="current query",
            context={"source": "line 1\nline 2\nline 3"},
            messages=[],
        )
        attempts = {"stream": 0}
        observed: dict[str, object] = {}

        def fake_estimate(messages: list[dict], **_kwargs: object) -> int:
            return 3000 if any(m["content"].startswith("Source:") for m in messages) else 15

        async def fake_stream(messages: list[dict], **_kwargs: object):
            attempts["stream"] += 1
            if attempts["stream"] == 1:
                raise main.PromptTooLongError(
                    "request (3100 tokens) exceeds the available context size (4096 tokens)",
                    prompt_tokens=3100,
                    context_limit=4096,
                )
            observed["messages"] = messages
            yield "recovered "
            yield "stream"

        async def run() -> list[str]:
            with (
                patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight count forbidden")),
                patch.object(main.token_estimator, "estimate", side_effect=fake_estimate),
                patch.object(main, "stream_ollama", new=fake_stream),
            ):
                response = await main.chat_stream(request)
                return [chunk async for chunk in response.body_iterator]

        chunks = asyncio.run(run())
        self.assertEqual(chunks, ["recovered ", "stream"])
        self.assertEqual(attempts["stream"], 2)
        self.assertEqual(observed["messages"][-1], {"role": "user", "content": "current query"})
        self.assertFalse(any(m["content"].startswith("Source:") for m in observed["messages"]))


if __name__ == "__main__":
    unittest.main()
