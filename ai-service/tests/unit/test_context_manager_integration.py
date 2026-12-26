from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import main
from app.services.runtime_config import runtime_config


class ContextManagerIntegrationTests(unittest.TestCase):
    def test_regular_chat_sends_managed_messages_to_ollama(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-regular",
            message="current query",
            context={"source": "optional context"},
            messages=[],
        )

        def count_tokens(messages: list[dict], **_kwargs: object) -> int:
            return 4000 if any(message["content"].startswith("Context:") for message in messages) else 10

        with (
            patch.object(main, "count_prompt_tokens", side_effect=count_tokens),
            patch.object(
                main,
                "chat_ollama",
                return_value={"content": "answer", "metrics": {}},
            ) as chat_ollama,
        ):
            response = main.chat(request)

        sent_messages = chat_ollama.call_args.args[0]
        self.assertEqual(response.response, "answer")
        self.assertEqual(sent_messages[-1], {"role": "user", "content": "current query"})
        self.assertFalse(any(message["content"].startswith("Context:") for message in sent_messages))

    def test_regular_chat_uses_generation_snapshot_when_runtime_config_changes(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-snapshot",
            message="current query",
            messages=[],
        )
        original = runtime_config.snapshot()
        observed_preflight: dict[str, object] = {}

        def count_tokens(_messages: list[dict], **kwargs: object) -> int:
            observed_preflight.update(kwargs)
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
                patch.object(main, "count_prompt_tokens", side_effect=count_tokens),
                patch.object(
                    main,
                    "chat_ollama",
                    return_value={"content": "answer", "metrics": {}},
                ) as chat_ollama,
                patch.object(main.context_manager, "allocate", wraps=main.context_manager.allocate) as allocate,
            ):
                main.chat(request)

            self.assertEqual(observed_preflight["model"], original.model)
            self.assertEqual(observed_preflight["num_ctx"], original.num_ctx)
            self.assertEqual(allocate.call_args.kwargs["num_ctx"], original.num_ctx)
            self.assertEqual(allocate.call_args.kwargs["response_reserve"], original.num_predict)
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

    def test_streaming_chat_sends_managed_messages_to_ollama(self) -> None:
        request = main.ChatRequest(
            conversationId="ctx-stream",
            message="current query",
            context={"source": "optional context"},
            messages=[],
        )
        observed: dict[str, object] = {}

        def count_tokens(messages: list[dict], **_kwargs: object) -> int:
            return 4000 if any(message["content"].startswith("Context:") for message in messages) else 10

        async def fake_stream(messages: list[dict], **_kwargs: object):
            observed["messages"] = messages
            yield "answer"

        async def run() -> list[str]:
            with (
                patch.object(main, "count_prompt_tokens", side_effect=count_tokens),
                patch.object(main, "stream_ollama", new=fake_stream),
            ):
                response = await main.chat_stream(request)
                return [chunk async for chunk in response.body_iterator]

        chunks = asyncio.run(run())
        sent_messages = observed["messages"]
        self.assertEqual(chunks, ["answer"])
        self.assertEqual(sent_messages[-1], {"role": "user", "content": "current query"})
        self.assertFalse(any(message["content"].startswith("Context:") for message in sent_messages))


if __name__ == "__main__":
    unittest.main()
