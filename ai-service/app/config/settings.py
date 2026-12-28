from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    # AI Service
    host: str = os.getenv(
        "AI_SERVICE_HOST",
        "127.0.0.1"
    )

    port: int = int(
        os.getenv("AI_SERVICE_PORT", "8000")
    )

    # Ollama
    ollama_base_url: str = os.getenv(
        "OLLAMA_BASE_URL",
        "http://127.0.0.1:11434"
    )

    ollama_model: str = os.getenv(
        "OLLAMA_MODEL",
        "qwen3.5:9b"
    )

    ollama_embedding_model: str = os.getenv(
        "OLLAMA_EMBEDDING_MODEL",
        "nomic-embed-text"
    )

    ollama_num_ctx: int = int(
        os.getenv("OLLAMA_NUM_CTX", "4096")
    )

    # Generation
    temperature: float = float(
        os.getenv("OLLAMA_TEMPERATURE", "0.2")
    )

    timeout: int = int(
        os.getenv("OLLAMA_TIMEOUT", "120")
    )

    archive_timeout: int = int(
        os.getenv("OLLAMA_ARCHIVE_TIMEOUT", "300")
    )

    smart_context_enabled: bool = os.getenv(
        "SMART_CONTEXT_ENABLED",
        "true"
    ).strip().lower() not in {"0", "false", "no", "off"}


settings = Settings()