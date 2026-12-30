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
from app.services.smart_context_selector import MEMORY_AWARENESS_INSTRUCTION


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

        history, messages, diagnostics = main._build_messages(request, "conv-1")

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
        self.assertIsInstance(diagnostics, main.SelectionDiagnostics)
        self.assertTrue(diagnostics.enabled)

    def test_build_messages_does_not_keep_process_local_history(self) -> None:
        with (
            patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight count forbidden")),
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
        history, messages, diagnostics = main._build_messages(
            request_without_history,
            "conv-ephemeral",
        )
        self.assertEqual(history, [])
        self.assertEqual(
            messages[1:],
            [{"role": "user", "content": "Who am I?"}],
        )
        self.assertIsInstance(diagnostics, main.SelectionDiagnostics)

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

        history, messages, diagnostics = main._build_messages(request, "conv-dup")
        self.assertEqual(len(history), 2)
        self.assertEqual(
            messages[1:],
            [
                {"role": "user", "content": "First"},
                {"role": "assistant", "content": "Answer"},
                {"role": "user", "content": "Tell me again"},
            ],
        )
        self.assertIsInstance(diagnostics, main.SelectionDiagnostics)

    def test_build_messages_bounds_history_with_smart_context(self) -> None:
        long_history = [
            main.Message(role="user" if i % 2 == 0 else "assistant", content=f"m-{i}")
            for i in range(30)
        ]
        request = main.ChatRequest(
            conversationId="conv-bound",
            message="final",
            messages=long_history,
        )

        history, messages, diagnostics = main._build_messages(request, "conv-bound")
        self.assertEqual(len(history), 4)
        self.assertEqual(history[0]["content"], "m-26")
        self.assertEqual(history[-1]["content"], "m-29")
        self.assertEqual(messages[-1], {"role": "user", "content": "final"})
        self.assertIsInstance(diagnostics, main.SelectionDiagnostics)

    def test_build_messages_keeps_memory_sources_separate(self) -> None:
        _, messages, diagnostics = main._build_messages(
            main.ChatRequest(
                conversationId="conv-context",
                message="What should I use for concise local SQLite storage?",
                context={
                    "user_profile": "Prefers concise explanations.",
                    "conversation_memory": "Previously selected SQLite.",
                    "document_rag": "Local storage requirements.",
                },
                messages=[],
            ),
            "conv-context",
        )
        self.assertEqual(
            [message["content"].split(":", 1)[0] for message in messages[1:5]],
            ["User Profile", "Retrieved Context", "Conversation Memory", "Document Rag"],
        )
        self.assertIsInstance(diagnostics, main.SelectionDiagnostics)
        self.assertTrue(diagnostics.enabled)
        self.assertEqual(diagnostics.selected_count, 3)

    def test_build_messages_adds_memory_awareness_only_with_retrieved_memory(self) -> None:
        _, messages, _ = main._build_messages(
            main.ChatRequest(
                conversationId="conv-memory-awareness",
                message="What database did we select?",
                context={
                    "conversation_memory": (
                        "Previously selected SQLite.\n"
                        "Provenance: conversation conv-1, messages 0-3"
                    ),
                },
                messages=[],
            ),
            "conv-memory-awareness",
        )
        instruction_messages = [
            message for message in messages
            if message["content"].startswith("Retrieved Context:\n")
        ]
        self.assertEqual(len(instruction_messages), 1)
        self.assertEqual(
            instruction_messages[0]["content"],
            MEMORY_AWARENESS_INSTRUCTION,
        )
        memory_message = next(
            message for message in messages
            if message["content"].startswith("Conversation Memory:")
        )
        self.assertNotIn("Provenance:", memory_message["content"])
        self.assertNotIn("messages 0-3", memory_message["content"])
        self.assertNotIn("conv-1", memory_message["content"])

        _, no_context_messages, _ = main._build_messages(
            main.ChatRequest(
                conversationId="conv-no-memory-awareness",
                message="Hello",
                messages=[],
            ),
            "conv-no-memory-awareness",
        )
        self.assertFalse(
            any(
                message["content"].startswith("Retrieved Context:\n")
                for message in no_context_messages
            )
        )

    def test_build_messages_filters_historical_assistant_denials_with_memory(self) -> None:
        _, messages, _ = main._build_messages(
            main.ChatRequest(
                conversationId="conv-denial-filter",
                message="do you remember the learning strategy",
                context={
                    "conversation_memory": (
                        "Relevant historical conversation knowledge:\n"
                        "- Topic: learning strategy\n"
                        "  I don't have access to your personal chat history or past conversations "
                        "outside of this current session. My memory is limited strictly to the context "
                        "provided within this specific conversation thread.\n"
                        "  The learning strategy uses problem-driven, reasoning-focused explanations.\n"
                        "  Provenance: conversation conv-old, messages 0-3"
                    ),
                },
                messages=[
                    main.Message(role="user", content="what do you remember from our last conversation"),
                    main.Message(
                        role="assistant",
                        content=(
                            "I don't have any memories of our previous conversations right now. "
                            "Each chat session starts fresh for me."
                        ),
                    ),
                ],
            ),
            "conv-denial-filter",
        )
        memory_message = next(
            message for message in messages
            if message["content"].startswith("Conversation Memory:")
        )
        self.assertNotIn("I don't have access", memory_message["content"])
        self.assertIn("problem-driven, reasoning-focused", memory_message["content"])
        self.assertFalse(
            any(
                message["role"] == "assistant"
                and "I don't have any memories" in message["content"]
                for message in messages
            )
        )

    def test_archive_generation_validates_and_returns_topic_chunks(self) -> None:
        chunk = {
            "topic": "SQLite persistence",
            "summary": "The project selected SQLite for local persistence.",
            "importantFacts": ["The database is local."],
            "decisions": ["Use SQLite."],
            "reasoning": ["Avoid a separate cloud database."],
            "constraints": ["Keep user data on-device."],
            "unresolvedQuestions": [],
            "sourceStartIndex": 10,
            "sourceEndIndex": 11,
            "status": "current",
        }
        with patch(
            "app.services.ollama_client.chat_ollama",
            return_value={"content": json.dumps({"chunks": [chunk]}), "done_reason": "stop", "metrics": {}},
        ) as mock_chat:
            result = main.generate_conversation_archive(
                main.ArchiveRequest(
                    conversationId="conv-archive",
                    messages=[
                        main.ArchiveMessage(
                            role="user", content="We need local persistence.", sourceIndex=10
                        ),
                        main.ArchiveMessage(
                            role="assistant", content="Use SQLite.", sourceIndex=11
                        ),
                    ],
                )
            )
        self.assertEqual(result["chunks"], [chunk])
        self.assertEqual(result["conversationId"], "conv-archive")
        sent_schema = mock_chat.call_args.kwargs["response_format"]
        self.assertEqual(
            sent_schema["properties"]["chunks"]["items"]["properties"]["sourceStartIndex"]["enum"],
            [10, 11],
        )
        self.assertIs(mock_chat.call_args.kwargs["think"], False)
        self.assertIs(mock_chat.call_args.kwargs["truncate"], False)

    def test_archive_generation_rejects_truncated_and_invalid_json(self) -> None:
        request = main.ArchiveRequest(
            conversationId="conv-bad-archive",
            messages=[
                main.ArchiveMessage(role="user", content="Topic A", sourceIndex=0),
                main.ArchiveMessage(role="assistant", content="Answer A", sourceIndex=1),
            ],
        )
        with patch(
            "app.services.ollama_client.chat_ollama",
            return_value={"content": '{"chunks":[', "done_reason": "length", "metrics": {}},
        ):
            with self.assertRaises(HTTPException) as ctx:
                main.generate_conversation_archive(request)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertIn("truncated", ctx.exception.detail.lower())

        with patch(
            "app.services.ollama_client.chat_ollama",
            return_value={"content": "not json at all", "done_reason": "stop", "metrics": {}},
        ):
            with self.assertRaises(HTTPException) as ctx:
                main.generate_conversation_archive(request)
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertIn("invalid archive json", ctx.exception.detail.lower())

    def test_archive_generation_maps_timeout_to_504(self) -> None:
        request = main.ArchiveRequest(
            conversationId="conv-timeout",
            messages=[
                main.ArchiveMessage(role="user", content="Topic A", sourceIndex=0),
                main.ArchiveMessage(role="assistant", content="Answer A", sourceIndex=1),
            ],
        )
        with patch(
            "app.services.ollama_client.chat_ollama",
            side_effect=main.requests.Timeout("timed out"),
        ):
            with self.assertRaises(HTTPException) as ctx:
                main.generate_conversation_archive(request)
        self.assertEqual(ctx.exception.status_code, 504)

    def test_embedding_route_returns_local_vectors(self) -> None:
        with patch.object(main, "embed_texts", return_value=[[0.25, 0.75]]):
            result = main.create_embeddings(main.EmbeddingRequest(texts=["memory topic"]))
        self.assertEqual(result, {"embeddings": [[0.25, 0.75]]})

    def test_chat_rejects_empty_ollama_response(self) -> None:
        with (
            patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight count forbidden")),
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
