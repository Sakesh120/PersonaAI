from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.services.token_estimator import TokenEstimator


CONTEXT_SAFETY_MARGIN = 32


class PromptTooLongError(Exception):
    """The tokenizer backend could not process a prompt larger than its context."""

    def __init__(
        self,
        message: str,
        *,
        prompt_tokens: int | None = None,
        context_limit: int | None = None,
    ) -> None:
        super().__init__(message)
        self.prompt_tokens = prompt_tokens
        self.context_limit = context_limit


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
    token_count_calls: int = 0
    cache_hits: int = 0
    overflow_errors: int = 0


TokenCounter = Callable[[list[dict]], int]


class ContextManager:
    def __init__(
        self,
        *,
        safety_margin: int = CONTEXT_SAFETY_MARGIN,
        token_estimator: TokenEstimator | None = None,
    ) -> None:
        if safety_margin < 0:
            raise ValueError("safety_margin must not be negative")
        self._safety_margin = safety_margin
        self._token_estimator = token_estimator

    @property
    def token_estimator(self) -> TokenEstimator | None:
        return self._token_estimator

    def allocate(
        self,
        messages: list[dict],
        *,
        num_ctx: int,
        response_reserve: int,
        token_counter: TokenCounter | None = None,
        model: str | None = None,
        think: bool = False,
        extra_safety_margin: int = 0,
    ) -> ContextAllocation:
        if num_ctx <= 0:
            raise ValueError("num_ctx must be positive")
        if response_reserve < 0:
            raise ValueError("response_reserve must not be negative")
        if extra_safety_margin < 0:
            raise ValueError("extra_safety_margin must not be negative")

        if token_counter is None:
            if self._token_estimator is None:
                raise ValueError("Either token_counter or token_estimator must be provided")
            estimator = self._token_estimator

            def _estimate(candidate: list[dict]) -> int:
                return estimator.estimate(candidate, model=model, think=think)

            resolved_counter: TokenCounter = _estimate
        else:
            resolved_counter = token_counter

        effective_margin = self._safety_margin + extra_safety_margin
        input_budget = num_ctx - response_reserve
        available_input_budget = input_budget - effective_margin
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

        count_cache: dict[tuple[tuple[str, str], ...], tuple[int | None, int | None]] = {}
        token_count_calls = 0
        cache_hits = 0
        overflow_errors = 0

        def assemble() -> list[dict]:
            return [
                *mandatory_system,
                *(m for m in optional_context if m["content"].strip()),
                *history,
                current_query,
            ]

        def count_with_meta(candidate: list[dict]) -> tuple[int | None, int | None]:
            nonlocal token_count_calls, cache_hits, overflow_errors
            key = tuple(
                (str(message.get("role", "")), str(message.get("content", "")))
                for message in candidate
            )
            if key in count_cache:
                cache_hits += 1
                return count_cache[key]

            token_count_calls += 1
            try:
                count = resolved_counter(candidate)
            except PromptTooLongError as error:
                overflow_errors += 1
                observed = (
                    error.prompt_tokens
                    if isinstance(error.prompt_tokens, int) and error.prompt_tokens >= 0
                    else None
                )
                result = (None, observed)
                count_cache[key] = result
                return result
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("token_counter must return a non-negative integer")
            result = (count, count)
            count_cache[key] = result
            return result

        def build_result(
            final_messages: list[dict],
            input_tokens: int,
            dropped_history_messages: int,
            trimmed_context_lines: int,
            removed_context_messages: int,
        ) -> ContextAllocation:
            return ContextAllocation(
                messages=final_messages,
                input_tokens=input_tokens,
                input_budget=input_budget,
                available_input_budget=available_input_budget,
                response_reserve=response_reserve,
                safety_margin=effective_margin,
                dropped_history_messages=dropped_history_messages,
                trimmed_optional_context_lines=trimmed_context_lines,
                removed_optional_context_messages=removed_context_messages,
                token_count_calls=token_count_calls,
                cache_hits=cache_hits,
                overflow_errors=overflow_errors,
            )

        def estimate_line_prefix(
            lines: list[str],
            low: int,
            high: int,
            base_tokens: int,
            known_count: int,
            known_tokens: int | None,
            cum_chars: list[int],
        ) -> int:
            if (
                known_tokens is not None
                and known_tokens > base_tokens
                and known_count > 0
                and cum_chars[known_count] > 0
            ):
                msg_budget = available_input_budget - base_tokens
                msg_tokens = known_tokens - base_tokens
                target_chars = int(cum_chars[known_count] * (msg_budget / msg_tokens) * 0.94)
                candidate_keep = low
                for idx in range(low, high + 1):
                    if cum_chars[idx] <= target_chars:
                        candidate_keep = idx
                    else:
                        break
                return candidate_keep
            return (low + high) // 2

        trimmed_context_lines = 0
        removed_context_messages = 0

        initial_candidate = assemble()
        input_tokens, prev_observed = count_with_meta(initial_candidate)
        if input_tokens is not None and input_tokens <= available_input_budget:
            return build_result(initial_candidate, input_tokens, 0, 0, 0)

        # Additional system messages are optional context in the active chat builder.
        # Drop an overflowing message whole first (O(1)). If dropping that single message
        # fits, jump directly to a character-proportional prefix using the active
        # estimator/counter counts (including prompt_tokens reported by overflow errors),
        # then verify with the counter before accepting.
        for context_index in range(len(optional_context) - 1, -1, -1):
            context_message = optional_context[context_index]
            original_content = context_message["content"]
            if not original_content.strip():
                optional_context.pop(context_index)
                continue
            original_lines = original_content.splitlines(keepends=True)

            context_message["content"] = ""
            without_message = assemble()
            without_count, without_observed = count_with_meta(without_message)

            if without_count is None or without_count > available_input_budget:
                # Removing this entire optional context message is still not enough.
                trimmed_context_lines += len(original_lines)
                removed_context_messages += 1
                optional_context.pop(context_index)
                prev_observed = without_observed
                continue

            # Boundary lies inside this message.
            cum_chars = [0]
            for line in original_lines:
                cum_chars.append(cum_chars[-1] + len(line))

            msg_budget = available_input_budget - without_count
            best_keep = 0
            best_count = without_count
            low = 1
            high = len(original_lines) - 1
            known_count = len(original_lines)
            known_tokens = prev_observed
            while low <= high:
                mid = estimate_line_prefix(
                    original_lines,
                    low,
                    high,
                    without_count,
                    known_count,
                    known_tokens,
                    cum_chars,
                )
                prefix = "".join(original_lines[:mid]).rstrip()
                context_message["content"] = prefix
                candidate = assemble()
                candidate_count, candidate_observed = count_with_meta(candidate)
                if candidate_count is not None and candidate_count <= available_input_budget:
                    best_keep = mid
                    best_count = candidate_count
                    # Accept immediately once verified within budget and utilizing >=80%
                    # of the optional-context budget, avoiding extra expensive prefills.
                    if (
                        mid == high
                        or msg_budget <= 0
                        or (candidate_count - without_count) >= int(msg_budget * 0.8)
                    ):
                        break
                    low = mid + 1
                else:
                    high = mid - 1
                    known_count = mid
                    known_tokens = candidate_observed

            trimmed_context_lines += len(original_lines) - best_keep
            if best_keep == 0:
                context_message["content"] = ""
                optional_context.pop(context_index)
                removed_context_messages += 1
            else:
                context_message["content"] = "".join(original_lines[:best_keep]).rstrip()
            return build_result(
                assemble(),
                best_count,
                0,
                trimmed_context_lines,
                removed_context_messages,
            )

        mandatory_messages = [*mandatory_system, current_query]
        mandatory_tokens, _ = count_with_meta(mandatory_messages)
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
        low = 1
        high = len(history)
        while low <= high:
            history_length = (low + high) // 2
            selected_history = history[-history_length:]
            candidate = [*mandatory_system, *optional_context, *selected_history, current_query]
            candidate_count, _ = count_with_meta(candidate)
            if candidate_count is not None and candidate_count <= available_input_budget:
                best_history_length = history_length
                best_count = candidate_count
                low = history_length + 1
            else:
                high = history_length - 1

        selected_history = history[-best_history_length:] if best_history_length else []
        dropped_history_messages = len(history) - best_history_length
        return build_result(
            [*mandatory_system, *optional_context, *selected_history, current_query],
            best_count,
            dropped_history_messages,
            trimmed_context_lines,
            removed_context_messages,
        )
