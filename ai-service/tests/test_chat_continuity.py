from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException

from app import main
from app.services import ollama_client


class _FakeStreamResponse:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    async def __aenter__(self) -> _FakeStreamResponse:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeAsyncClient:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def stream(self, *_args: object, **_kwargs: object) -> _FakeStreamResponse:
        return _FakeStreamResponse(self._lines)


class ChatContinuityTests(unittest.TestCase):
    def test_build_messages_uses_caller_history_and_normalizes_ai_role(self) -> None:
        request = main.ChatRequest(
            conversationId="conv-1",
            message="What is my name?",
            messages=[
                main.Message(role="user", content="My name is Ada."),
                main.Message(role="ai", content="Nice to meet you, Ada."),
            ],
        )

        history, messages = main._build_messages(request, "conv-1")

        self.assertEqual(
            history,
            [
                {"role": "user", "content": "My name is Ada."},
                {"role": "assistant", "content": "Nice to meet you, Ada."},
            ],
        )
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(
            messages[1:],
            [
                {"role": "user", "content": "My name is Ada."},
                {"role": "assistant", "content": "Nice to meet you, Ada."},
                {"role": "user", "content": "What is my name?"},
            ],
        )

    def test_build_messages_does_not_keep_process_local_history(self) -> None:
        with (
            patch.object(main, "count_prompt_tokens", return_value=10),
            patch.object(
                main,
                "chat_ollama",
                return_value={"content": "Hi Ada!", "metrics": {}},
            ),
        ):
            main.chat(
                main.ChatRequest(
                    conversationId="conv-ephemeral",
                    message="My name is Ada.",
                    messages=[],
                )
            )

        request_without_history = main.ChatRequest(
            conversationId="conv-ephemeral",
            message="Who am I?",
        )
        history, messages = main._build_messages(request_without_history, "conv-ephemeral")
        self.assertEqual(history, [])
        self.assertEqual(
            messages[1:],
            [{"role": "user", "content": "Who am I?"}],
        )

    def test_build_messages_dedupes_trailing_current_user_message(self) -> None:
        request = main.ChatRequest(
            conversationId="conv-dup",
            message="Tell me again",
            messages=[
                main.Message(role="user", content="First"),
                main.Message(role="assistant", content="Answer"),
                main.Message(role="user", content="Tell me again"),
            ],
        )

        history, messages = main._build_messages(request, "conv-dup")
        self.assertEqual(len(history), 2)
        self.assertEqual(
            messages[1:],
            [
                {"role": "user", "content": "First"},
                {"role": "assistant", "content": "Answer"},
                {"role": "user", "content": "Tell me again"},
            ],
        )

    def test_build_messages_bounds_history_to_max(self) -> None:
        long_history = [
            main.Message(role="user" if i % 2 == 0 else "assistant", content=f"m-{i}")
            for i in range(30)
        ]
        request = main.ChatRequest(
            conversationId="conv-bound",
            message="final",
            messages=long_history,
        )

        history, messages = main._build_messages(request, "conv-bound")
        self.assertEqual(len(history), main.MAX_HISTORY_MESSAGES)
        self.assertEqual(history[0]["content"], "m-10")
        self.assertEqual(messages[-1], {"role": "user", "content": "final"})

    def test_chat_rejects_empty_ollama_response(self) -> None:
        with (
            patch.object(main, "count_prompt_tokens", return_value=10),
            patch.object(
                main,
                "chat_ollama",
                return_value={"content": "   ", "metrics": {}},
            ),
        ):
            with self.assertRaises(HTTPException) as ctx:
                main.chat(main.ChatRequest(conversationId="c", message="hi", messages=[]))
        self.assertEqual(ctx.exception.status_code, 502)

    def test_stream_ollama_raises_on_error_chunk(self) -> None:
        lines = [
            json.dumps({"message": {"content": "partial"}, "done": False}),
            json.dumps({"error": "model crashed"}),
        ]

        async def run() -> list[str]:
            chunks: list[str] = []
            with patch.object(
                ollama_client.httpx,
                "AsyncClient",
                return_value=_FakeAsyncClient(lines),
            ):
                async for chunk in ollama_client.stream_ollama([]):
                    chunks.append(chunk)
            return chunks

        with self.assertRaisesRegex(RuntimeError, "model crashed"):
            asyncio.run(run())

    def test_stream_ollama_raises_when_done_missing(self) -> None:
        lines = [
            json.dumps({"message": {"content": "partial"}, "done": False}),
        ]

        async def run() -> list[str]:
            chunks: list[str] = []
            with patch.object(
                ollama_client.httpx,
                "AsyncClient",
                return_value=_FakeAsyncClient(lines),
            ):
                async for chunk in ollama_client.stream_ollama([]):
                    chunks.append(chunk)
            return chunks

        with self.assertRaisesRegex(RuntimeError, "ended before completion"):
            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
