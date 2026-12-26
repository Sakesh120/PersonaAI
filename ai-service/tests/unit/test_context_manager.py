from __future__ import annotations

import unittest

from app.services.context_manager import ContextBudgetError, ContextManager


def count_test_tokens(messages: list[dict]) -> int:
    return sum(len(message["content"].split()) + 2 for message in messages)


class ContextManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = ContextManager(safety_margin=2)

    def test_keeps_a_conversation_that_fits(self) -> None:
        messages = [
            {"role": "system", "content": "Follow instructions."},
            {"role": "user", "content": "Hello there."},
            {"role": "assistant", "content": "Hi there."},
            {"role": "user", "content": "What next?"},
        ]

        allocation = self.manager.allocate(
            messages,
            num_ctx=64,
            response_reserve=8,
            token_counter=count_test_tokens,
        )

        self.assertEqual(allocation.messages, messages)
        self.assertEqual(allocation.input_tokens, count_test_tokens(messages))
        self.assertEqual(allocation.input_budget, 56)
        self.assertEqual(allocation.available_input_budget, 54)

    def test_trims_optional_context_before_history(self) -> None:
        messages = [
            {"role": "system", "content": "Follow instructions."},
            {
                "role": "system",
                "content": "Context:\nkeep this\nremove these many words now",
            },
            {"role": "user", "content": "older question"},
            {"role": "assistant", "content": "older answer"},
            {"role": "user", "content": "current query"},
        ]

        allocation = self.manager.allocate(
            messages,
            num_ctx=27,
            response_reserve=4,
            token_counter=count_test_tokens,
        )

        self.assertTrue(allocation.messages[1]["content"].startswith("Context:\nkeep this"))
        self.assertEqual(allocation.dropped_history_messages, 0)
        self.assertGreater(allocation.trimmed_optional_context_lines, 0)
        self.assertEqual(allocation.messages[-1], messages[-1])

    def test_budgets_profile_archive_and_documents_as_separate_sources(self) -> None:
        messages = [
            {"role": "system", "content": "Rules"},
            {"role": "system", "content": "Profile: concise"},
            {"role": "system", "content": "Archive: Vue framework choice"},
            {"role": "system", "content": "Document: " + "reference " * 8},
            {"role": "user", "content": "previous query"},
            {"role": "assistant", "content": "previous answer"},
            {"role": "user", "content": "follow-up"},
        ]

        allocation = self.manager.allocate(
            messages,
            num_ctx=30,
            response_reserve=4,
            token_counter=count_test_tokens,
        )

        self.assertIn(messages[1], allocation.messages)
        self.assertIn(messages[2], allocation.messages)
        self.assertNotIn(messages[3], allocation.messages)
        self.assertEqual(allocation.messages[-1], messages[-1])
        self.assertEqual(allocation.dropped_history_messages, 0)

    def test_drops_old_history_first_and_keeps_newest_messages(self) -> None:
        messages = [
            {"role": "system", "content": "Rules"},
            {"role": "user", "content": "old user words"},
            {"role": "assistant", "content": "old reply words"},
            {"role": "user", "content": "new user"},
            {"role": "assistant", "content": "new reply"},
            {"role": "user", "content": "current"},
        ]

        allocation = self.manager.allocate(
            messages,
            num_ctx=21,
            response_reserve=4,
            token_counter=count_test_tokens,
        )

        self.assertEqual(allocation.dropped_history_messages, 2)
        self.assertEqual(
            [message["content"] for message in allocation.messages[1:-1]],
            ["new user", "new reply"],
        )

    def test_large_optional_context_is_reduced_without_truncating_query(self) -> None:
        current_query = " ".join(f"query{i}" for i in range(10))
        messages = [
            {"role": "system", "content": "Rules"},
            {"role": "system", "content": "Context:\n" + ("fact " * 40)},
            {"role": "user", "content": current_query},
        ]

        allocation = self.manager.allocate(
            messages,
            num_ctx=40,
            response_reserve=8,
            token_counter=count_test_tokens,
        )

        self.assertEqual(allocation.messages[-1]["content"], current_query)
        self.assertLess(allocation.input_tokens, 40 - 8)
        self.assertGreater(allocation.trimmed_optional_context_lines, 0)

    def test_very_long_current_query_fails_without_truncation(self) -> None:
        current_query = " ".join(f"query{i}" for i in range(20))
        messages = [
            {"role": "system", "content": "Rules"},
            {"role": "user", "content": current_query},
        ]

        with self.assertRaisesRegex(ContextBudgetError, "current user query"):
            self.manager.allocate(
                messages,
                num_ctx=24,
                response_reserve=6,
                token_counter=count_test_tokens,
            )
        self.assertEqual(messages[-1]["content"], current_query)

    def test_system_instructions_cannot_be_dropped_to_fit(self) -> None:
        messages = [
            {"role": "system", "content": " ".join(["mandatory"] * 10)},
            {"role": "user", "content": "query"},
        ]

        with self.assertRaisesRegex(ContextBudgetError, "current user query"):
            self.manager.allocate(
                messages,
                num_ctx=20,
                response_reserve=4,
                token_counter=count_test_tokens,
            )

    def test_configured_context_size_changes_available_budget(self) -> None:
        messages = [
            {"role": "system", "content": "Rules"},
            {"role": "user", "content": "current"},
            {"role": "assistant", "content": "recent response"},
            {"role": "user", "content": "current query"},
        ]

        small = self.manager.allocate(
            messages,
            num_ctx=18,
            response_reserve=4,
            token_counter=count_test_tokens,
        )
        large = self.manager.allocate(
            messages,
            num_ctx=40,
            response_reserve=4,
            token_counter=count_test_tokens,
        )

        self.assertEqual(small.available_input_budget, 12)
        self.assertEqual(large.available_input_budget, 34)
        self.assertGreater(small.dropped_history_messages, large.dropped_history_messages)

    def test_final_prompt_preserves_the_full_response_reserve(self) -> None:
        messages = [
            {"role": "system", "content": "Rules"},
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old response"},
            {"role": "user", "content": "current query"},
        ]

        allocation = self.manager.allocate(
            messages,
            num_ctx=24,
            response_reserve=6,
            token_counter=count_test_tokens,
        )

        self.assertLessEqual(
            allocation.input_tokens + allocation.response_reserve + allocation.safety_margin,
            24,
        )

    def test_binary_search_and_memoization_avoid_linear_token_count_calls(self) -> None:
        many_lines = ["Context:"] + [f"line {i} alpha beta gamma delta" for i in range(40)]
        messages = [
            {"role": "system", "content": "Rules"},
            {"role": "system", "content": "\n".join(many_lines)},
            {"role": "user", "content": "current"},
        ]
        seen_calls = 0

        def counting(candidate: list[dict]) -> int:
            nonlocal seen_calls
            seen_calls += 1
            return count_test_tokens(candidate)

        allocation = self.manager.allocate(
            messages,
            num_ctx=120,
            response_reserve=10,
            token_counter=counting,
        )

        self.assertLessEqual(allocation.input_tokens, allocation.available_input_budget)
        self.assertGreater(allocation.trimmed_optional_context_lines, 0)
        # Linear trimming would take ~20+ calls; binary search should stay well under 12.
        self.assertLessEqual(seen_calls, 10)
        self.assertEqual(allocation.token_count_calls, seen_calls)


if __name__ == "__main__":
    unittest.main()
