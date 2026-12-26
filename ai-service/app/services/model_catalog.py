from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MiB = 1024 * 1024
GiB = 1024 * 1024 * 1024


@dataclass(frozen=True)
class ModelArchitectureParams:
    """Architecture parameters used for KV cache estimation when available."""

    num_layers: int | None = None
    num_kv_heads: int | None = None
    num_attention_heads: int | None = None
    head_dim: int | None = None
    embedding_length: int | None = None
    full_attention_interval: int | None = None  # e.g., hybrid linear+full attention (qwen35)
    is_hybrid_attention: bool = False
    provenance: str = "unavailable"  # "measured" | "heuristic_estimate" | "unavailable"


@dataclass(frozen=True)
class CatalogModel:
    """Extensible definition for downloadable local Ollama models & quantization variants."""

    name: str
    display_name: str
    family: str
    architecture: str
    parameters_b: float
    quantization: str
    approx_file_size_bytes: int  # persistent disk download size (distinct from runtime memory!)
    context_length_max: int
    quality_tier: int  # relative ranking within catalog (higher = generally more capable)
    base_model: str = ""
    quantization_bits: float | None = None
    ollama_compatible: bool = True
    capabilities: tuple[str, ...] = ("completion",)
    arch_params: ModelArchitectureParams = field(default_factory=ModelArchitectureParams)
    summary: str = ""
    tradeoffs: str = ""
    supports_thinking: bool = False
    is_multimodal: bool = False
    tags: tuple[str, ...] = ()

    @property
    def download_size_bytes(self) -> int:
        return self.approx_file_size_bytes

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "base_model": self.base_model or self.name.split(":")[0],
            "family": self.family,
            "architecture": self.architecture,
            "parameters_b": self.parameters_b,
            "quantization": self.quantization,
            "quantization_bits": self.quantization_bits,
            "ollama_compatible": self.ollama_compatible,
            "approx_file_size_bytes": self.approx_file_size_bytes,
            "download_size_bytes": self.approx_file_size_bytes,
            "context_length_max": self.context_length_max,
            "quality_tier": self.quality_tier,
            "capabilities": list(self.capabilities),
            "summary": self.summary,
            "tradeoffs": self.tradeoffs,
            "supports_thinking": self.supports_thinking,
            "is_multimodal": self.is_multimodal,
            "tags": list(self.tags),
        }


class ModelCatalog:
    """Family-extensible catalog registry. Additional model families and quantization variants can be registered cleanly."""

    def __init__(self, models: list[CatalogModel] | None = None) -> None:
        self._models: dict[str, CatalogModel] = {}
        for model in models or []:
            self.register(model)

    def register(self, model: CatalogModel) -> None:
        self._models[model.name.lower()] = model

    def list_models(self, *, family: str | None = None) -> list[CatalogModel]:
        items = list(self._models.values())
        if family:
            target = family.lower()
            items = [item for item in items if item.family.lower() == target]
        return sorted(items, key=lambda item: (item.quality_tier, item.approx_file_size_bytes))

    def get(self, name: str) -> CatalogModel | None:
        key = name.strip().lower()
        if key in self._models:
            return self._models[key]
        if f"{key}:latest" in self._models:
            return self._models[f"{key}:latest"]
        return None

    def families(self) -> list[str]:
        return sorted({item.family for item in self._models.values()})


def _build_default_qwen_catalog() -> list[CatalogModel]:
    """Curated Qwen starter catalog with distinct quantization variants.

    Exact installed metadata from Ollama (/api/tags & /api/show) always overrides
    catalog approximations once a model is installed locally.
    """
    qwen3_4b_arch = ModelArchitectureParams(
        num_layers=36,
        num_kv_heads=8,
        num_attention_heads=32,
        head_dim=128,
        embedding_length=2560,
        provenance="heuristic_estimate",
    )
    qwen3_8b_arch = ModelArchitectureParams(
        num_layers=36,
        num_kv_heads=8,
        num_attention_heads=32,
        head_dim=128,
        embedding_length=4096,
        provenance="heuristic_estimate",
    )
    return [
        CatalogModel(
            name="qwen2.5:1.5b",
            display_name="Qwen 2.5 1.5B (Q4_K_M)",
            base_model="qwen2.5:1.5b",
            family="qwen",
            architecture="qwen2",
            parameters_b=1.5,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(1.0 * GiB),
            context_length_max=32768,
            quality_tier=10,
            capabilities=("completion", "tools"),
            arch_params=ModelArchitectureParams(
                num_layers=28,
                num_kv_heads=2,
                num_attention_heads=12,
                head_dim=128,
                embedding_length=1536,
                provenance="heuristic_estimate",
            ),
            summary="Ultra-lightweight model for constrained laptops or heavy multitasking.",
            tradeoffs="Lowest memory use and fastest responsiveness, but noticeably weaker reasoning and nuance.",
            tags=("lightweight", "cpu-friendly"),
        ),
        CatalogModel(
            name="qwen3:1.7b",
            display_name="Qwen 3 1.7B (Q4_K_M)",
            base_model="qwen3:1.7b",
            family="qwen",
            architecture="qwen3",
            parameters_b=1.7,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(1.4 * GiB),
            context_length_max=40960,
            quality_tier=20,
            capabilities=("completion", "tools", "thinking"),
            arch_params=ModelArchitectureParams(
                num_layers=28,
                num_kv_heads=8,
                num_attention_heads=16,
                head_dim=128,
                embedding_length=2048,
                provenance="heuristic_estimate",
            ),
            summary="Modern compact Qwen3 model with strong responsiveness on modest hardware.",
            tradeoffs="Much lighter than 4B-9B models; lower depth on complex reasoning tasks.",
            supports_thinking=True,
            tags=("lightweight", "cpu-friendly", "thinking"),
        ),
        CatalogModel(
            name="qwen2.5:3b",
            display_name="Qwen 2.5 3B (Q4_K_M)",
            base_model="qwen2.5:3b",
            family="qwen",
            architecture="qwen2",
            parameters_b=3.1,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(1.9 * GiB),
            context_length_max=32768,
            quality_tier=30,
            capabilities=("completion", "tools"),
            arch_params=ModelArchitectureParams(
                num_layers=36,
                num_kv_heads=2,
                num_attention_heads=16,
                head_dim=128,
                embedding_length=2048,
                provenance="heuristic_estimate",
            ),
            summary="Good everyday assistant for 8 GB systems or busy 16 GB laptops.",
            tradeoffs="Noticeably better fluency than 1.5B while keeping KV cache compact.",
            tags=("balanced", "cpu-friendly"),
        ),
        CatalogModel(
            name="qwen3:4b",
            display_name="Qwen 3 4B (Q4_K_M)",
            base_model="qwen3:4b",
            family="qwen",
            architecture="qwen3",
            parameters_b=4.0,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(2.5 * GiB),
            context_length_max=40960,
            quality_tier=40,
            capabilities=("completion", "tools", "thinking"),
            arch_params=qwen3_4b_arch,
            summary="Strong quality-per-GB balance for laptops with integrated graphics.",
            tradeoffs="More memory-friendly than 8B-9B models; slightly higher KV cache than Qwen2.5 3B.",
            supports_thinking=True,
            tags=("balanced", "recommended-mid", "thinking"),
        ),
        CatalogModel(
            name="qwen3:4b-q8_0",
            display_name="Qwen 3 4B (Q8_0)",
            base_model="qwen3:4b",
            family="qwen",
            architecture="qwen3",
            parameters_b=4.0,
            quantization="Q8_0",
            quantization_bits=8.0,
            approx_file_size_bytes=int(4.3 * GiB),
            context_length_max=40960,
            quality_tier=44,
            capabilities=("completion", "tools", "thinking"),
            arch_params=qwen3_4b_arch,
            summary="Higher-precision 8-bit quantization of Qwen 3 4B with reduced quantization loss.",
            tradeoffs="Uses ~70% more RAM and disk than Q4_K_M for modest quality gains.",
            supports_thinking=True,
            tags=("high-precision", "thinking"),
        ),
        CatalogModel(
            name="qwen3.5:4b",
            display_name="Qwen 3.5 4B (Q4_K_M)",
            base_model="qwen3.5:4b",
            family="qwen",
            architecture="qwen35",
            parameters_b=4.5,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(3.4 * GiB),
            context_length_max=262144,
            quality_tier=50,
            capabilities=("completion", "vision", "tools", "thinking"),
            arch_params=ModelArchitectureParams(
                num_layers=None,
                num_kv_heads=None,
                num_attention_heads=None,
                head_dim=None,
                embedding_length=None,
                is_hybrid_attention=True,
                provenance="unavailable",
            ),
            summary="Newer compact Qwen3.5 option with multimodal and thinking support.",
            tradeoffs="Hybrid architecture and vision support add estimation uncertainty and overhead.",
            supports_thinking=True,
            is_multimodal=True,
            tags=("balanced", "hybrid", "vision", "thinking"),
        ),
        CatalogModel(
            name="qwen3:8b",
            display_name="Qwen 3 8B (Q4_K_M)",
            base_model="qwen3:8b",
            family="qwen",
            architecture="qwen3",
            parameters_b=8.2,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(5.2 * GiB),
            context_length_max=40960,
            quality_tier=60,
            capabilities=("completion", "tools", "thinking"),
            arch_params=qwen3_8b_arch,
            summary="High-quality general assistant for 16 GB+ systems under light/balanced multitasking or GPU VRAM.",
            tradeoffs="Slower on CPU-only laptops; competes with heavy background apps on 16 GB RAM.",
            supports_thinking=True,
            tags=("high-quality", "thinking"),
        ),
        CatalogModel(
            name="qwen3.5:9b",
            display_name="Qwen 3.5 9B (Q4_K_M)",
            base_model="qwen3.5:9b",
            family="qwen",
            architecture="qwen35",
            parameters_b=9.7,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(6.6 * GiB),
            context_length_max=262144,
            quality_tier=70,
            capabilities=("completion", "vision", "tools", "thinking"),
            arch_params=ModelArchitectureParams(
                embedding_length=4096,
                is_hybrid_attention=True,
                provenance="unavailable",
            ),
            summary="High-capability multimodal model; PersonaAI's original fixed baseline.",
            tradeoffs="Demanding on 16 GB CPU-only machines; leaves little multitasking headroom under balanced/heavy loads.",
            supports_thinking=True,
            is_multimodal=True,
            tags=("high-quality", "hybrid", "vision", "thinking"),
        ),
        CatalogModel(
            name="qwen3:8b-q8_0",
            display_name="Qwen 3 8B (Q8_0)",
            base_model="qwen3:8b",
            family="qwen",
            architecture="qwen3",
            parameters_b=8.2,
            quantization="Q8_0",
            quantization_bits=8.0,
            approx_file_size_bytes=int(8.7 * GiB),
            context_length_max=40960,
            quality_tier=64,
            capabilities=("completion", "tools", "thinking"),
            arch_params=qwen3_8b_arch,
            summary="Higher-precision 8-bit quantization of Qwen 3 8B for 24-32 GB+ systems or 12 GB+ GPUs.",
            tradeoffs="Significantly larger disk and runtime memory footprint than Q4_K_M.",
            supports_thinking=True,
            tags=("high-precision", "gpu-preferred", "thinking"),
        ),
        CatalogModel(
            name="qwen3:14b",
            display_name="Qwen 3 14B (Q4_K_M)",
            base_model="qwen3:14b",
            family="qwen",
            architecture="qwen3",
            parameters_b=14.8,
            quantization="Q4_K_M",
            quantization_bits=4.5,
            approx_file_size_bytes=int(9.3 * GiB),
            context_length_max=40960,
            quality_tier=80,
            capabilities=("completion", "tools", "thinking"),
            arch_params=ModelArchitectureParams(
                num_layers=40,
                num_kv_heads=8,
                num_attention_heads=40,
                head_dim=128,
                embedding_length=5120,
                provenance="heuristic_estimate",
            ),
            summary="Desktop-class reasoning quality for 24-32 GB+ RAM or 12 GB+ discrete GPU systems.",
            tradeoffs="Too heavy for most 16 GB laptops without a discrete GPU.",
            supports_thinking=True,
            tags=("flagship", "gpu-preferred", "thinking"),
        ),
    ]


default_catalog = ModelCatalog(_build_default_qwen_catalog())
