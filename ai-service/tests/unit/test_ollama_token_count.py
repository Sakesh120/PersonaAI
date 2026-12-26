from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from app.services.context_manager import ContextManager, PromptTooLongError
from app.services import ollama_client


class OllamaTokenCountTests(unittest.TestCase):
    def test_counts_with_a_single_token_local_chat_request(self) -> None:
        response = Mock()
        response.json.return_value = {"prompt_eval_count": 23}

        with patch.object(ollama_client.requests, "post", return_value=response) as post:
            count = ollama_client.count_prompt_tokens(
                [{"role": "user", "content": "hello"}],
                model="local-model",
                num_ctx=4096,
                think=True,
                keep_alive="10m",
            )

        self.assertEqual(count, 23)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "local-model")
        self.assertTrue(payload["think"])
        self.assertEqual(payload["keep_alive"], "10m")
        self.assertIs(payload["truncate"], False)
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hello"}])
        self.assertEqual(payload["options"]["num_ctx"], 4096)
        self.assertEqual(payload["options"]["num_predict"], 1)

    def test_prompt_exceeding_context_is_reported_as_overflow(self) -> None:
        response = Mock()
        response.text = "input length exceeds context length"
        response.raise_for_status.side_effect = ollama_client.requests.HTTPError("too long")

        with patch.object(ollama_client.requests, "post", return_value=response):
            with self.assertRaises(PromptTooLongError):
                ollama_client.count_prompt_tokens(
                    [{"role": "user", "content": "large prompt"}],
                    model="local-model",
                    num_ctx=512,
                )

    def test_context_manager_retries_after_explicit_overflow(self) -> None:
        messages = [
            {"role": "system", "content": "instructions"},
            {"role": "system", "content": "Context:\nlarge optional context"},
            {"role": "user", "content": "question"},
        ]
        attempts: list[list[dict]] = []

        def count(candidate: list[dict]) -> int:
            attempts.append(candidate)
            if any(message["content"].startswith("Context:") for message in candidate):
                raise PromptTooLongError("input length exceeds context length")
            return 10

        allocation = ContextManager(safety_margin=0).allocate(
            messages,
            num_ctx=512,
            response_reserve=64,
            token_counter=count,
        )

        self.assertGreater(len(attempts), 1)
        self.assertFalse(any(message["content"].startswith("Context:") for message in allocation.messages))
        self.assertEqual(allocation.input_tokens, 10)

    def test_unrelated_ollama_error_remains_visible(self) -> None:
        response = Mock()
        response.status_code = 404
        response.text = "model not found"
        response.raise_for_status.side_effect = ollama_client.requests.HTTPError("model not found")

        with patch.object(ollama_client.requests, "post", return_value=response):
            with self.assertRaisesRegex(ollama_client.requests.HTTPError, "model not found"):
                ollama_client.count_prompt_tokens(
                    [{"role": "user", "content": "hello"}],
                    model="missing-model",
                    num_ctx=512,
                )

    def test_ollama_040_available_context_size_error_is_classified_with_counts(self) -> None:
        response = Mock()
        response.status_code = 400
        response.text = (
            '{"error":"request (5855 tokens) exceeds the available context size (4096 tokens), try increasing it"}'
        )
        response.raise_for_status.side_effect = ollama_client.requests.HTTPError("400 Client Error")

        with patch.object(ollama_client.requests, "post", return_value=response):
            with self.assertRaises(PromptTooLongError) as ctx:
                ollama_client.count_prompt_tokens(
                    [{"role": "user", "content": "very large prompt"}],
                    model="qwen3.5:9b",
                    num_ctx=4096,
                )

        self.assertEqual(ctx.exception.prompt_tokens, 5855)
        self.assertEqual(ctx.exception.context_limit, 4096)

    def test_chat_ollama_classifies_overflow_and_forwards_format_and_truncate(self) -> None:
        response = Mock()
        response.status_code = 400
        response.text = (
            '{"error":"request (3100 tokens) exceeds the available context size (2048 tokens), try increasing it"}'
        )
        response.raise_for_status.side_effect = ollama_client.requests.HTTPError("400 Client Error")

        with patch.object(ollama_client.requests, "post", return_value=response) as post:
            with self.assertRaises(PromptTooLongError) as ctx:
                ollama_client.chat_ollama(
                    [{"role": "user", "content": "huge"}],
                    model="qwen3.5:9b",
                    num_ctx=2048,
                    truncate=False,
                    response_format="json",
                )

        self.assertEqual(ctx.exception.prompt_tokens, 3100)
        payload = post.call_args.kwargs["json"]
        self.assertIs(payload["truncate"], False)
        self.assertEqual(payload["format"], "json")

    def test_context_canceled_and_invalid_option_are_not_overflow(self) -> None:
        for detail in (
            '{"error":"context canceled"}',
            '{"error":"model \'missing\' not found"}',
            '{"error":"internal server error"}',
            '{"error":"invalid num_ctx option"}',
        ):
            self.assertFalse(ollama_client.is_context_overflow_error(detail, 500))


if __name__ == "__main__":
    unittest.main()
