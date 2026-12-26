from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.context_manager import ContextManager
from app.services.ollama_client import check_ollama, count_prompt_tokens
from app.services.runtime_config import runtime_config


@unittest.skipUnless(
    os.getenv("OLLAMA_INTEGRATION_TESTS") == "1",
    "Set OLLAMA_INTEGRATION_TESTS=1 to run the local Ollama integration check.",
)
class OllamaContextIntegrationTests(unittest.TestCase):
    def test_context_manager_counts_with_the_configured_local_model(self) -> None:
        config = runtime_config.snapshot()
        ollama = check_ollama()
        if not ollama.get("available"):
            self.skipTest("Local Ollama is unavailable")
        installed = {str(name).lower() for name in ollama.get("models", [])}
        if config.model.lower() not in installed:
            self.skipTest(f"Configured model {config.model!r} is not installed")

        messages = [
            {"role": "system", "content": "Answer briefly."},
            {"role": "user", "content": "Reply with one word."},
        ]
        allocation = ContextManager().allocate(
            messages,
            num_ctx=config.num_ctx,
            response_reserve=min(16, config.num_ctx // 2),
            token_counter=lambda candidate: count_prompt_tokens(
                candidate,
                model=config.model,
                num_ctx=config.num_ctx,
                keep_alive=config.keep_alive,
            ),
        )

        self.assertGreater(allocation.input_tokens, 0)
        self.assertLessEqual(
            allocation.input_tokens + allocation.response_reserve + allocation.safety_margin,
            config.num_ctx,
        )


if __name__ == "__main__":
    unittest.main()
