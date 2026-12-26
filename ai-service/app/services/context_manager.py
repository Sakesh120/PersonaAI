from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


CONTEXT_SAFETY_MARGIN = 32


class PromptTooLongError(Exception):
    """The tokenizer backend could not process a prompt larger than its context."""


class ContextBudgetError(ValueError):
    """Mandatory prompt content cannot fit while preserving generation capacity."""


@dataclass(frozen=True)
class ContextAllocation:
    messages: list[dict]
    input_tokens: int
    input_budget: int
    available_input_budget: int
    response_reserve: int
    safety_margin: int
    dropped_history_messages: int
    trimmed_optional_context_lines: int
    removed_optional_context_messages: int


TokenCounter = Callable[[list[dict]], int]


class ContextManager:
    def __init__(self, *, safety_margin: int = CONTEXT_SAFETY_MARGIN) -> None:
        if safety_margin < 0:
            raise ValueError("safety_margin must not be negative")
        self._safety_margin = safety_margin

    def allocate(
        self,
        messages: list[dict],
        *,
        num_ctx: int,
        response_reserve: int,
        token_counter: TokenCounter,
    ) -> ContextAllocation:
        if num_ctx <= 0:
            raise ValueError("num_ctx must be positive")
        if response_reserve < 0:
            raise ValueError("response_reserve must not be negative")

        input_budget = num_ctx - response_reserve
        available_input_budget = input_budget - self._safety_margin
        if available_input_budget <= 0:
            raise ContextBudgetError(
                "The configured context window cannot preserve the response reserve "
                "and safety margin."
            )

        if not messages or messages[-1].get("role") != "user":
            raise ValueError("messages must end with the current user message")

        copied = [dict(message) for message in messages]
        current_query = copied[-1]
        mandatory_system = copied[:1] if copied[0].get("role") == "system" else []
        prior_messages = copied[len(mandatory_system):-1]
        optional_context = [m for m in prior_messages if m.get("role") == "system"]
        history = [m for m in prior_messages if m.get("role") != "system"]

        def assemble() -> list[dict]:
            return [
                *mandatory_system,
                *(m for m in optional_context if m["content"].strip()),
                *history,
                current_query,
            ]

        def count_if_processable(candidate: list[dict]) -> int | None:
            try:
                count = token_counter(candidate)
            except PromptTooLongError:
                return None
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("token_counter must return a non-negative integer")
            return count

        trimmed_context_lines = 0
        removed_context_messages = 0

        input_tokens = count_if_processable(assemble())
        if input_tokens is not None and input_tokens <= available_input_budget:
            return self._result(
                assemble(), input_tokens, available_input_budget, response_reserve,
                0, trimmed_context_lines, removed_context_messages, input_budget,
            )

        # Additional system messages are optional context in the active chat builder.
        for context_index in range(len(optional_context) - 1, -1, -1):
            context_message = optional_context[context_index]
            while context_message["content"].strip():
                lines = context_message["content"].splitlines(keepends=True)
                if len(lines) > 1:
                    context_message["content"] = "".join(lines[:-1]).rstrip()
                else:
                    context_message["content"] = ""
                trimmed_context_lines += 1
                if not context_message["content"]:
                    optional_context.pop(context_index)
                    removed_context_messages += 1

                input_tokens = count_if_processable(assemble())
                if input_tokens is not None and input_tokens <= available_input_budget:
                    return self._result(
                        assemble(), input_tokens, available_input_budget, response_reserve,
                        0, trimmed_context_lines, removed_context_messages, input_budget,
                    )

        mandatory_messages = [*mandatory_system, current_query]
        mandatory_tokens = count_if_processable(mandatory_messages)
        if mandatory_tokens is None:
            detail = "System instructions and the current user query exceed the configured context window."
            raise ContextBudgetError(detail)
        if mandatory_tokens > available_input_budget:
            detail = (
                "System instructions and the current user query require "
                f"{mandatory_tokens} input tokens, exceeding the available budget "
                f"of {available_input_budget}."
            )
            raise ContextBudgetError(detail)

        best_history_length = 0
        best_count = mandatory_tokens
        low = 0
        high = len(history)
        while low <= high:
            history_length = (low + high) // 2
            selected_history = history[-history_length:] if history_length else []
            candidate = [*mandatory_system, *optional_context, *selected_history, current_query]
            candidate_count = count_if_processable(candidate)
            if candidate_count is not None and candidate_count <= available_input_budget:
                best_history_length = history_length
                best_count = candidate_count
                low = history_length + 1
            else:
                high = history_length - 1

        selected_history = history[-best_history_length:] if best_history_length else []
        dropped_history_messages = len(history) - best_history_length
        return self._result(
            [*mandatory_system, *optional_context, *selected_history, current_query],
            best_count,
            available_input_budget,
            response_reserve,
            dropped_history_messages,
            trimmed_context_lines,
            removed_context_messages,
            input_budget,
        )

    def _result(
        self,
        messages: list[dict],
        input_tokens: int,
        available_input_budget: int,
        response_reserve: int,
        dropped_history_messages: int,
        trimmed_optional_context_lines: int,
        removed_optional_context_messages: int,
        input_budget: int,
    ) -> ContextAllocation:
        return ContextAllocation(
            messages=messages,
            input_tokens=input_tokens,
            input_budget=input_budget,
            available_input_budget=available_input_budget,
            response_reserve=response_reserve,
            safety_margin=self._safety_margin,
            dropped_history_messages=dropped_history_messages,
            trimmed_optional_context_lines=trimmed_optional_context_lines,
            removed_optional_context_messages=removed_optional_context_messages,
        )
