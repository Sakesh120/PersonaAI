from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.services.hardware_service import HardwareCapability, ResourceAvailability
from app.services.model_catalog import (
    CatalogModel,
    ModelArchitectureParams,
    ModelCatalog,
    default_catalog,
)
from app.services.reserve_policy import (
    DEFAULT_MULTITASKING_PROFILE,
    MultitaskingProfileId,
    ReservePolicy,
    get_reserve_policy,
    list_reserve_policies,
)

MiB = 1024 * 1024
GiB = 1024 * 1024 * 1024

DEFAULT_CONTEXT_PROFILES: tuple[int, ...] = (2048, 4096, 8192, 16384)
HYBRID_ARCH_MARKERS = ("qwen35", "qwen3_5", "mamba", "jamba", "nemotron_h", "rwkv", "granite_hybrid")


@dataclass(frozen=True)
class CandidateModel:
    """Normalized model metadata from Ollama (measured) and/or curated catalog (estimate)."""

    name: str
    display_name: str
    source: str  # "installed" | "catalog"
    is_installed: bool
    family: str | None = None
    architecture: str | None = None
    parameters_b: float | None = None
    quantization: str | None = None
    quantization_bits: float | None = None
    ollama_compatible: bool = True
    file_size_bytes: int | None = None  # persistent disk download size
    file_size_provenance: str = "unavailable"  # "measured" | "heuristic_estimate" | "unavailable"
    context_length_max: int | None = None
    capabilities: tuple[str, ...] = ()
    arch_params: ModelArchitectureParams = field(default_factory=ModelArchitectureParams)
    is_multimodal: bool = False
    is_loaded: bool = False
    loaded_size_bytes: int | None = None
    loaded_vram_bytes: int | None = None
    loaded_context_length: int | None = None
    quality_tier: int | None = None
    summary: str = ""
    tradeoffs: str = ""
    metadata_provenance: str = "heuristic_estimate"  # "measured" | "heuristic_estimate"


@dataclass(frozen=True)
class MemoryBreakdown:
    # Persistent disk storage (clearly separated from loaded runtime memory!)
    download_size_bytes: int
    download_size_provenance: str
    # Runtime memory (model weights + overhead + recurrent state, excluding KV cache)
    weights_bytes: int
    weights_provenance: str
    recurrent_state_bytes: int
    runtime_overhead_bytes: int
    runtime_overhead_provenance: str
    runtime_memory_bytes: int  # weights + recurrent + overhead
    # Context memory (KV cache scaling with num_ctx)
    kv_cache_bytes: int
    kv_cache_provenance: str  # "measured" | "architecture_calculated" | "heuristic_estimate"
    kv_cache_uncertainty_pct: int
    kv_cache_note: str
    # Multitasking reserve policy (static total RAM / discrete VRAM reserve)
    multitasking_reserve_bytes: int
    multitasking_reserve_provenance: str
    os_reserve_bytes: int  # alias for compatibility with earlier consumers
    os_reserve_provenance: str
    # Totals
    total_model_bytes: int  # runtime_memory_bytes + kv_cache_bytes
    total_with_reserve_bytes: int
    # Placement (static hardware capability; NEVER treats iGPU shared memory as VRAM)
    estimated_vram_bytes: int
    estimated_system_ram_bytes: int
    placement: str  # "gpu_full" | "gpu_partial" | "unified_memory" | "cpu_only"
    # Optional measured runtime data from /api/ps (only populated in Runtime Fit Monitor)
    loaded_size_bytes: int | None = None
    loaded_vram_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["total_with_os_reserve_bytes"] = self.total_with_reserve_bytes
        return data


@dataclass(frozen=True)
class ContextEvaluation:
    num_ctx: int
    label: str
    fit_status: str  # "comfortable" | "tight" | "marginal" | "exceeds_profile" | "incompatible"
    fits_profile: bool
    memory: MemoryBreakdown
    headroom_bytes: int | None
    warnings: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["memory"] = self.memory.to_dict()
        return data


@dataclass(frozen=True)
class HardwareModelEvaluation:
    """Hardware-only evaluation (zero dependence on live free RAM or free commit)."""

    model: CandidateModel
    hardware_fit: str  # "comfortable" | "tight" | "marginal" | "exceeds_profile" | "incompatible"
    meets_profile: bool
    recommended_num_ctx: int | None
    suggested_context_range: dict[str, int | None]
    memory_at_recommended_ctx: MemoryBreakdown
    context_profiles: list[ContextEvaluation]
    performance_class: str  # "lightweight_responsive" | "balanced" | "heavy_slower"
    performance_label: str
    confidence: str  # "high" | "medium" | "low"
    reasons: list[str]
    warnings: list[str]
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.model.name,
            "display_name": self.model.display_name,
            "source": self.model.source,
            "is_installed": self.model.is_installed,
            "family": self.model.family,
            "architecture": self.model.architecture,
            "parameters_b": self.model.parameters_b,
            "quantization": self.model.quantization,
            "quantization_bits": self.model.quantization_bits,
            "ollama_compatible": self.model.ollama_compatible,
            "download_size_bytes": self.memory_at_recommended_ctx.download_size_bytes,
            "download_size_provenance": self.memory_at_recommended_ctx.download_size_provenance,
            "file_size_bytes": self.model.file_size_bytes,
            "file_size_provenance": self.model.file_size_provenance,
            "context_length_max": self.model.context_length_max,
            "capabilities": list(self.model.capabilities),
            "is_multimodal": self.model.is_multimodal,
            "quality_tier": self.model.quality_tier,
            "summary": self.model.summary,
            "tradeoffs": self.model.tradeoffs,
            "metadata_provenance": self.model.metadata_provenance,
            "hardware_fit": self.hardware_fit,
            "meets_profile": self.meets_profile,
            "recommended_num_ctx": self.recommended_num_ctx,
            "suggested_context_range": self.suggested_context_range,
            "memory": self.memory_at_recommended_ctx.to_dict(),
            "context_profiles": [p.to_dict() for p in self.context_profiles],
            "performance_class": self.performance_class,
            "performance_label": self.performance_label,
            "confidence": self.confidence,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "score": round(self.score, 2),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_params_b(value: str | int | float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1e9 if value > 1000 else float(value)
    text = str(value).strip().upper()
    match = re.search(r"(\d+(?:\.\d+)?)\s*([BMK])?", text)
    if not match:
        return None
    number = float(match.group(1))
    suffix = match.group(2)
    if suffix == "M":
        return number / 1000.0
    if suffix == "K":
        return number / 1_000_000.0
    return number


def _infer_quant_bits(quantization: str | None) -> float | None:
    if not quantization:
        return None
    q = quantization.upper()
    match = re.search(r"(?:Q|IQ)(\d)", q)
    if match:
        base = float(match.group(1))
        if "K_M" in q:
            return base + 0.5
        if "K_L" in q:
            return base + 0.8
        if "K_S" in q:
            return base + 0.2
        return base
    if "F16" in q or "BF16" in q:
        return 16.0
    if "F32" in q:
        return 32.0
    return None


def _infer_quality_tier(
    parameters_b: float | None,
    quant_bits: float | None,
    catalog_entry: CatalogModel | None,
) -> int:
    if catalog_entry is not None:
        return catalog_entry.quality_tier
    if parameters_b is None:
        base = 30
    elif parameters_b < 2.2:
        base = 15
    elif parameters_b < 3.6:
        base = 30
    elif parameters_b < 5.5:
        base = 48
    elif parameters_b < 10.5:
        base = 62
    elif parameters_b < 20.0:
        base = 80
    else:
        base = 92
    if quant_bits is not None and quant_bits >= 7.5:
        base += 4
    elif quant_bits is not None and quant_bits <= 3.5:
        base -= 4
    return base


def _parse_arch_params_from_show(
    show_info: dict[str, Any] | None,
    architecture: str | None,
    catalog_entry: CatalogModel | None,
) -> ModelArchitectureParams:
    model_info = (show_info or {}).get("model_info") or {}
    arch_lower = (architecture or "").lower()
    is_hybrid = any(marker in arch_lower for marker in HYBRID_ARCH_MARKERS)

    def _find_int(*suffixes: str) -> int | None:
        for key, value in model_info.items():
            key_lower = key.lower()
            if any(key_lower.endswith(suffix) for suffix in suffixes):
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, float)):
                    return int(value)
        return None

    num_layers = _find_int(".block_count")
    num_kv_heads = _find_int(".attention.head_count_kv")
    num_attention_heads = _find_int(".attention.head_count")
    key_length = _find_int(".attention.key_length")
    value_length = _find_int(".attention.value_length")
    embedding_length = _find_int(".embedding_length")
    full_attn_interval = _find_int(".full_attention_interval")

    if full_attn_interval is not None and full_attn_interval > 1:
        is_hybrid = True
    if any(
        token in key.lower()
        for key in model_info
        for token in (".ssm.", ".recurrent.", "linear_attn")
    ):
        is_hybrid = True

    head_dim: int | None = None
    if key_length is not None and value_length is not None:
        head_dim = int(round((key_length + value_length) / 2))
    elif key_length is not None:
        head_dim = key_length
    elif embedding_length is not None and num_attention_heads:
        head_dim = embedding_length // num_attention_heads

    if num_layers and num_kv_heads and head_dim:
        return ModelArchitectureParams(
            num_layers=num_layers,
            num_kv_heads=num_kv_heads,
            num_attention_heads=num_attention_heads,
            head_dim=head_dim,
            embedding_length=embedding_length,
            full_attention_interval=full_attn_interval,
            is_hybrid_attention=is_hybrid,
            provenance="measured",
        )

    if catalog_entry is not None:
        return ModelArchitectureParams(
            num_layers=num_layers or catalog_entry.arch_params.num_layers,
            num_kv_heads=num_kv_heads or catalog_entry.arch_params.num_kv_heads,
            num_attention_heads=num_attention_heads or catalog_entry.arch_params.num_attention_heads,
            head_dim=head_dim or catalog_entry.arch_params.head_dim,
            embedding_length=embedding_length or catalog_entry.arch_params.embedding_length,
            full_attention_interval=full_attn_interval or catalog_entry.arch_params.full_attention_interval,
            is_hybrid_attention=is_hybrid or catalog_entry.arch_params.is_hybrid_attention,
            provenance=catalog_entry.arch_params.provenance,
        )

    return ModelArchitectureParams(
        num_layers=num_layers,
        num_kv_heads=num_kv_heads,
        num_attention_heads=num_attention_heads,
        head_dim=head_dim,
        embedding_length=embedding_length,
        full_attention_interval=full_attn_interval,
        is_hybrid_attention=is_hybrid,
        provenance="unavailable",
    )


def build_candidate_models(
    installed_models: list[dict[str, Any]],
    *,
    show_details_by_name: dict[str, dict[str, Any]] | None = None,
    loaded_models: list[dict[str, Any]] | None = None,
    catalog: ModelCatalog = default_catalog,
    include_catalog: bool = True,
) -> list[CandidateModel]:
    """Merge Ollama installed metadata with optional curated catalog entries."""
    show_map = show_details_by_name or {}
    loaded_map = {
        str(item.get("name") or item.get("model") or "").lower(): item
        for item in (loaded_models or [])
    }
    candidates: list[CandidateModel] = []
    seen_names: set[str] = set()

    for item in installed_models:
        raw_name = str(item.get("name") or item.get("model") or "").strip()
        if not raw_name:
            continue
        key = raw_name.lower()
        seen_names.add(key)

        catalog_entry = catalog.get(raw_name)
        details = item.get("details") or {}
        show_info = show_map.get(raw_name) or show_map.get(key) or {}
        model_info = show_info.get("model_info") or {}
        capabilities = tuple(show_info.get("capabilities") or (catalog_entry.capabilities if catalog_entry else ()))

        architecture = (
            model_info.get("general.architecture")
            or details.get("family")
            or (catalog_entry.architecture if catalog_entry else None)
        )
        family = (
            details.get("family")
            or (catalog_entry.family if catalog_entry else None)
            or architecture
        )
        raw_param_count = model_info.get("general.parameter_count")
        parameters_b = (
            _parse_params_b(raw_param_count)
            or _parse_params_b(details.get("parameter_size"))
            or (catalog_entry.parameters_b if catalog_entry else None)
        )
        quantization = details.get("quantization_level") or (catalog_entry.quantization if catalog_entry else None)
        quant_bits = _infer_quant_bits(quantization) or (catalog_entry.quantization_bits if catalog_entry else None)

        file_size = item.get("size")
        if isinstance(file_size, (int, float)) and file_size > 0:
            file_size_bytes = int(file_size)
            file_size_prov = "measured"
        elif catalog_entry is not None:
            file_size_bytes = catalog_entry.approx_file_size_bytes
            file_size_prov = "heuristic_estimate"
        else:
            file_size_bytes = None
            file_size_prov = "unavailable"

        ctx_max: int | None = None
        for k, v in model_info.items():
            if k.lower().endswith(".context_length") and isinstance(v, (int, float)):
                ctx_max = int(v)
                break
        if ctx_max is None and catalog_entry is not None:
            ctx_max = catalog_entry.context_length_max

        arch_params = _parse_arch_params_from_show(show_info, architecture, catalog_entry)
        is_multimodal = (
            "vision" in {c.lower() for c in capabilities}
            or (catalog_entry.is_multimodal if catalog_entry else False)
        )

        loaded_entry = loaded_map.get(key)
        candidates.append(
            CandidateModel(
                name=raw_name,
                display_name=catalog_entry.display_name if catalog_entry else raw_name,
                source="installed",
                is_installed=True,
                family=str(family) if family else None,
                architecture=str(architecture) if architecture else None,
                parameters_b=round(parameters_b, 2) if parameters_b is not None else None,
                quantization=str(quantization) if quantization else None,
                quantization_bits=quant_bits,
                ollama_compatible=catalog_entry.ollama_compatible if catalog_entry else True,
                file_size_bytes=file_size_bytes,
                file_size_provenance=file_size_prov,
                context_length_max=ctx_max,
                capabilities=capabilities,
                arch_params=arch_params,
                is_multimodal=is_multimodal,
                is_loaded=loaded_entry is not None,
                loaded_size_bytes=int(loaded_entry["size"]) if loaded_entry and isinstance(loaded_entry.get("size"), (int, float)) else None,
                loaded_vram_bytes=int(loaded_entry["size_vram"]) if loaded_entry and isinstance(loaded_entry.get("size_vram"), (int, float)) else None,
                loaded_context_length=int(loaded_entry["context_length"]) if loaded_entry and isinstance(loaded_entry.get("context_length"), (int, float)) else None,
                quality_tier=_infer_quality_tier(parameters_b, quant_bits, catalog_entry),
                summary=catalog_entry.summary if catalog_entry else "Installed local Ollama model.",
                tradeoffs=catalog_entry.tradeoffs if catalog_entry else "Trade-offs depend on local model architecture and quantization.",
                metadata_provenance="measured" if show_info else "heuristic_estimate",
            )
        )

    if include_catalog:
        for entry in catalog.list_models():
            if entry.name.lower() in seen_names:
                continue
            candidates.append(
                CandidateModel(
                    name=entry.name,
                    display_name=entry.display_name,
                    source="catalog",
                    is_installed=False,
                    family=entry.family,
                    architecture=entry.architecture,
                    parameters_b=entry.parameters_b,
                    quantization=entry.quantization,
                    quantization_bits=entry.quantization_bits,
                    ollama_compatible=entry.ollama_compatible,
                    file_size_bytes=entry.approx_file_size_bytes,
                    file_size_provenance="heuristic_estimate",
                    context_length_max=entry.context_length_max,
                    capabilities=entry.capabilities,
                    arch_params=entry.arch_params,
                    is_multimodal=entry.is_multimodal,
                    quality_tier=entry.quality_tier,
                    summary=entry.summary,
                    tradeoffs=entry.tradeoffs,
                    metadata_provenance="heuristic_estimate",
                )
            )

    return candidates


def _estimate_weights_bytes(model: CandidateModel) -> tuple[int, str]:
    """Estimate model weight bytes using measured artifact size when available, else params + quantization."""
    if model.file_size_bytes is not None and model.file_size_bytes > 0:
        return model.file_size_bytes, model.file_size_provenance
    params_b = model.parameters_b or 4.0
    bits = model.quantization_bits or _infer_quant_bits(model.quantization) or 5.0
    # Convert bits/param to GiB/B with slight tensor metadata overhead (+10%)
    gib_per_b = (bits / 8.0) * 1.10
    return int(params_b * gib_per_b * GiB), "heuristic_estimate"


def _estimate_kv_cache_bytes(
    model: CandidateModel,
    num_ctx: int,
    kv_bytes_per_element: int = 2,
) -> tuple[int, int, str, int, str]:
    """Return (kv_bytes, recurrent_state_bytes, provenance, uncertainty_pct, note)."""
    arch = model.arch_params
    params_b = model.parameters_b or 4.0

    if arch.num_layers and arch.num_kv_heads and arch.head_dim:
        if arch.is_hybrid_attention and arch.full_attention_interval and arch.full_attention_interval > 1:
            full_layers = math.ceil(arch.num_layers / arch.full_attention_interval)
            kv_bytes = 2 * full_layers * arch.num_kv_heads * arch.head_dim * num_ctx * kv_bytes_per_element
            recurrent_layers = max(0, arch.num_layers - full_layers)
            recurrent_bytes = int(recurrent_layers * 8 * MiB)
            return (
                int(kv_bytes),
                recurrent_bytes,
                "architecture_calculated",
                25,
                (
                    f"Calculated for ~{full_layers} full-attention layers (interval "
                    f"{arch.full_attention_interval}) + heuristic recurrent-state buffer "
                    f"for hybrid architecture ({model.architecture})."
                ),
            )

        kv_bytes = 2 * arch.num_layers * arch.num_kv_heads * arch.head_dim * num_ctx * kv_bytes_per_element
        provenance = "architecture_calculated" if arch.provenance == "measured" else "heuristic_estimate"
        uncertainty = 12 if provenance == "architecture_calculated" else 25
        note = (
            "Calculated from Ollama model_info layer/KV-head dimensions assuming FP16 KV cache."
            if provenance == "architecture_calculated"
            else "Calculated from catalog architecture assumptions (FP16 KV cache); verify after download."
        )
        return int(kv_bytes), 0, provenance, uncertainty, note

    if arch.is_hybrid_attention:
        mb_per_1k = max(24.0, min(140.0, 14.0 * params_b))
        kv_bytes = int((num_ctx / 1024.0) * mb_per_1k * MiB)
        recurrent_bytes = int(max(128, params_b * 36) * MiB)
        return (
            kv_bytes,
            recurrent_bytes,
            "heuristic_estimate",
            40,
            (
                f"Heuristic estimate for hybrid architecture ({model.architecture or 'unknown'}); "
                "exact full-attention layer ratio not exposed in metadata."
            ),
        )

    mb_per_1k = max(28.0, min(220.0, 20.0 * params_b))
    kv_bytes = int((num_ctx / 1024.0) * mb_per_1k * MiB)
    return (
        kv_bytes,
        0,
        "heuristic_estimate",
        35,
        "Heuristic fallback estimate (layer/KV-head dimensions unavailable); assumes FP16 KV cache.",
    )


def estimate_memory_for_hardware(
    model: CandidateModel,
    num_ctx: int,
    capability: HardwareCapability,
    policy: ReservePolicy,
    *,
    kv_bytes_per_element: int = 2,
) -> MemoryBreakdown:
    """Pure static memory estimate using HardwareCapability and ReservePolicy only.

    Never reads live available RAM, live available commit, or live available VRAM.
    Never treats integrated GPU shared system memory as dedicated VRAM or extra RAM.
    """
    weights_bytes, weights_prov = _estimate_weights_bytes(model)
    download_size = model.file_size_bytes if (model.file_size_bytes and model.file_size_bytes > 0) else weights_bytes
    download_prov = model.file_size_provenance if (model.file_size_bytes and model.file_size_bytes > 0) else weights_prov

    kv_bytes, recurrent_bytes, kv_prov, kv_uncertainty, kv_note = _estimate_kv_cache_bytes(
        model, num_ctx, kv_bytes_per_element=kv_bytes_per_element
    )

    runtime_overhead = int(550 * MiB + weights_bytes * 0.05)
    if model.is_multimodal:
        runtime_overhead += int(450 * MiB)

    runtime_memory_bytes = weights_bytes + recurrent_bytes + runtime_overhead
    total_model_bytes = runtime_memory_bytes + kv_bytes
    multitasking_reserve = policy.compute_ram_reserve_bytes(capability.total_physical_ram_bytes)

    primary_gpu = capability.primary_gpu
    if capability.is_unified_memory:
        placement = "unified_memory"
        est_vram = 0
        est_sys_ram = total_model_bytes
    elif primary_gpu and primary_gpu.gpu_type == "discrete" and primary_gpu.dedicated_vram_bytes:
        usable_vram = max(0, primary_gpu.dedicated_vram_bytes - policy.vram_reserve_bytes)
        if usable_vram >= total_model_bytes:
            placement = "gpu_full"
            est_vram = total_model_bytes
            est_sys_ram = int(350 * MiB)
        elif usable_vram >= int(1.5 * GiB):
            placement = "gpu_partial"
            est_vram = usable_vram
            est_sys_ram = max(int(350 * MiB), total_model_bytes - usable_vram)
        else:
            placement = "cpu_only"
            est_vram = 0
            est_sys_ram = total_model_bytes
    else:
        # Integrated GPUs & unknown adapters: shared system memory is NEVER treated as VRAM.
        placement = "cpu_only"
        est_vram = 0
        est_sys_ram = total_model_bytes

    return MemoryBreakdown(
        download_size_bytes=download_size,
        download_size_provenance=download_prov,
        weights_bytes=weights_bytes,
        weights_provenance=weights_prov,
        recurrent_state_bytes=recurrent_bytes,
        runtime_overhead_bytes=runtime_overhead,
        runtime_overhead_provenance="heuristic_estimate",
        runtime_memory_bytes=runtime_memory_bytes,
        kv_cache_bytes=kv_bytes,
        kv_cache_provenance=kv_prov,
        kv_cache_uncertainty_pct=kv_uncertainty,
        kv_cache_note=kv_note,
        multitasking_reserve_bytes=multitasking_reserve,
        multitasking_reserve_provenance="policy_configured",
        os_reserve_bytes=multitasking_reserve,
        os_reserve_provenance="policy_configured",
        total_model_bytes=total_model_bytes,
        total_with_reserve_bytes=total_model_bytes + multitasking_reserve,
        estimated_vram_bytes=est_vram,
        estimated_system_ram_bytes=est_sys_ram,
        placement=placement,
        loaded_size_bytes=None,
        loaded_vram_bytes=None,
    )


def _format_ctx_label(num_ctx: int) -> str:
    if num_ctx >= 1024 and num_ctx % 1024 == 0:
        return f"{num_ctx // 1024}K"
    return str(num_ctx)


def _context_note(num_ctx: int) -> str:
    if num_ctx <= 2048:
        return "Compact context; lowest KV cache cost and fastest prompt handling."
    if num_ctx <= 4096:
        return "Balanced everyday default for multi-turn chat."
    if num_ctx <= 8192:
        return "Extended context for longer prompts; noticeably higher KV cache memory."
    return "Large context allocation; longer context does not automatically improve conversational continuity."


def _classify_performance(
    model: CandidateModel,
    placement: str,
) -> tuple[str, str]:
    """Qualitative performance category only (never invents tokens-per-second)."""
    params_b = model.parameters_b or 4.0
    if placement == "gpu_full":
        if params_b <= 9.5:
            return "lightweight_responsive", "Lightweight / responsive (GPU-accelerated)"
        return "balanced", "Balanced (GPU-accelerated)"
    if placement == "gpu_partial":
        if params_b <= 4.5:
            return "lightweight_responsive", "Lightweight / responsive (partial GPU offload)"
        if params_b <= 10.0:
            return "balanced", "Balanced (partial GPU offload)"
        return "heavy_slower", "Heavy / slower (partial GPU offload)"
    # CPU-only or unified memory
    if params_b <= 3.5:
        return "lightweight_responsive", "Lightweight / responsive"
    if params_b <= 6.0:
        return "balanced", "Balanced"
    return "heavy_slower", "Heavy / slower"


def _compute_confidence(model: CandidateModel, mem: MemoryBreakdown) -> str:
    if mem.weights_provenance == "measured" and mem.kv_cache_provenance == "architecture_calculated":
        return "high"
    if model.arch_params.is_hybrid_attention and mem.kv_cache_provenance == "heuristic_estimate":
        return "low"
    if mem.weights_provenance == "measured" or mem.kv_cache_provenance == "architecture_calculated":
        return "medium"
    return "low"


def evaluate_model_context_for_hardware(
    model: CandidateModel,
    num_ctx: int,
    capability: HardwareCapability,
    policy: ReservePolicy,
) -> ContextEvaluation:
    """Evaluate a model at a specific context size strictly against static hardware + reserve policy."""
    warnings: list[str] = []
    mem = estimate_memory_for_hardware(model, num_ctx, capability, policy)

    if not model.ollama_compatible:
        warnings.append("Model is not marked compatible with Ollama.")
        return ContextEvaluation(
            num_ctx=num_ctx,
            label=_format_ctx_label(num_ctx),
            fit_status="incompatible",
            fits_profile=False,
            memory=mem,
            headroom_bytes=None,
            warnings=warnings,
            note=_context_note(num_ctx),
        )

    if model.context_length_max is not None and num_ctx > model.context_length_max:
        warnings.append(
            f"Requested context ({num_ctx}) exceeds model limit ({model.context_length_max})."
        )
        return ContextEvaluation(
            num_ctx=num_ctx,
            label=_format_ctx_label(num_ctx),
            fit_status="incompatible",
            fits_profile=False,
            memory=mem,
            headroom_bytes=None,
            warnings=warnings,
            note=_context_note(num_ctx),
        )

    total_phys = capability.total_physical_ram_bytes
    if total_phys is None:
        warnings.append("Total physical RAM could not be detected; fit cannot be guaranteed.")
        return ContextEvaluation(
            num_ctx=num_ctx,
            label=_format_ctx_label(num_ctx),
            fit_status="marginal",
            fits_profile=False,
            memory=mem,
            headroom_bytes=None,
            warnings=warnings,
            note=_context_note(num_ctx),
        )

    if mem.placement == "gpu_full":
        # Host RAM only needs runtime process overhead plus full multitasking reserve
        usable_budget = max(0, total_phys - mem.multitasking_reserve_bytes)
        headroom = usable_budget - mem.estimated_system_ram_bytes
    else:
        usable_budget = max(0, total_phys - mem.multitasking_reserve_bytes)
        headroom = usable_budget - mem.estimated_system_ram_bytes

    # Headroom bands relative to the target multitasking profile budget
    if headroom >= int(1.8 * GiB):
        fit_status = "comfortable"
        fits = True
    elif headroom >= int(0.6 * GiB):
        fit_status = "tight"
        fits = True
        warnings.append(
            f"Fits {policy.label} with moderate headroom (~{headroom / GiB:.1f} GiB above reserve)."
        )
    elif headroom >= 0:
        fit_status = "marginal"
        fits = False
        warnings.append(
            f"Barely fits {policy.label} (~{headroom / GiB:.1f} GiB headroom); may feel sluggish under multitasking."
        )
    else:
        fit_status = "exceeds_profile"
        fits = False
        warnings.append(
            f"Exceeds {policy.label} memory budget by ~{abs(headroom) / GiB:.1f} GiB "
            f"(after reserving ~{mem.multitasking_reserve_bytes / GiB:.1f} GiB)."
        )

    if mem.placement == "cpu_only" and num_ctx >= 8192:
        warnings.append(
            "Larger context on CPU-only inference raises KV cache memory and prompt processing time."
        )

    return ContextEvaluation(
        num_ctx=num_ctx,
        label=_format_ctx_label(num_ctx),
        fit_status=fit_status,
        fits_profile=fits,
        memory=mem,
        headroom_bytes=headroom,
        warnings=warnings,
        note=_context_note(num_ctx),
    )


def _pick_profile_context(profiles: list[ContextEvaluation]) -> ContextEvaluation:
    fitting = [p for p in profiles if p.fits_profile]
    if not fitting:
        # Return smallest context so callers can show exact deficit
        return profiles[0]
    by_ctx = {p.num_ctx: p for p in fitting}
    if 4096 in by_ctx and by_ctx[4096].fit_status == "comfortable":
        if 8192 in by_ctx and by_ctx[8192].fit_status == "comfortable":
            return by_ctx[8192]
        return by_ctx[4096]
    if 4096 in by_ctx:
        return by_ctx[4096]
    return max(fitting, key=lambda p: p.num_ctx)


def evaluate_model_for_hardware(
    model: CandidateModel,
    capability: HardwareCapability,
    policy: ReservePolicy,
    *,
    context_profiles: tuple[int, ...] = DEFAULT_CONTEXT_PROFILES,
) -> HardwareModelEvaluation:
    profiles = [
        evaluate_model_context_for_hardware(model, ctx, capability, policy)
        for ctx in context_profiles
    ]
    chosen = _pick_profile_context(profiles)
    meets_profile = any(p.fits_profile for p in profiles)

    fitting_ctxs = [p.num_ctx for p in profiles if p.fits_profile]
    comfortable_ctxs = [p.num_ctx for p in profiles if p.fit_status == "comfortable"]
    suggested_range = {
        "min_ctx": min(fitting_ctxs) if fitting_ctxs else None,
        "recommended_ctx": chosen.num_ctx if meets_profile else None,
        "max_comfortable_ctx": max(comfortable_ctxs) if comfortable_ctxs else (max(fitting_ctxs) if fitting_ctxs else None),
    }

    perf_class, perf_label = _classify_performance(model, chosen.memory.placement)
    confidence = _compute_confidence(model, chosen.memory)

    reasons: list[str] = []
    warnings: list[str] = list(chosen.warnings)

    if chosen.memory.placement == "gpu_full":
        reasons.append("Fits fully in dedicated GPU VRAM under this profile.")
    elif chosen.memory.placement == "gpu_partial":
        reasons.append("Partially offloads to dedicated GPU VRAM with remaining layers in system RAM.")
    elif chosen.memory.placement == "unified_memory":
        reasons.append("Runs inside the unified memory pool.")
    else:
        reasons.append("Runs on CPU and system RAM (integrated GPU shared memory excluded).")

    if chosen.fit_status == "comfortable":
        reasons.append(
            f"Comfortable fit for {policy.label} with ~{(chosen.headroom_bytes or 0) / GiB:.1f} GiB headroom above reserve."
        )
    elif chosen.fit_status == "tight":
        reasons.append(f"Fits {policy.label}, though headroom is narrower than comfortable targets.")

    if chosen.memory.weights_provenance == "measured":
        reasons.append(f"Artifact size measured from Ollama ({chosen.memory.download_size_bytes / GiB:.2f} GiB on disk).")
    else:
        warnings.append(
            f"Download/weight size is an estimate (~{chosen.memory.download_size_bytes / GiB:.2f} GiB); exact size is known after install."
        )

    if chosen.memory.kv_cache_provenance == "heuristic_estimate":
        warnings.append(
            f"KV cache estimate carries ±{chosen.memory.kv_cache_uncertainty_pct}% uncertainty."
        )
    elif model.arch_params.is_hybrid_attention:
        warnings.append(
            f"Hybrid architecture ({model.architecture}); KV + recurrent estimate carries ±{chosen.memory.kv_cache_uncertainty_pct}% uncertainty."
        )

    if model.is_multimodal:
        warnings.append("Multimodal model includes vision projector overhead.")

    # Deterministic hardware-only score (does NOT reward is_installed or read live free RAM!)
    fit_bonus = {
        "comfortable": 200.0,
        "tight": 115.0,
        "marginal": 20.0,
        "exceeds_profile": -120.0,
        "incompatible": -300.0,
    }[chosen.fit_status]

    quality_score = float((model.quality_tier or 30) * 1.4)
    ctx_bonus = 8.0 if chosen.num_ctx >= 4096 else 0.0
    gpu_bonus = 10.0 if chosen.memory.placement == "gpu_full" else (4.0 if chosen.memory.placement == "gpu_partial" else 0.0)
    # Slight preference against high-uncertainty hybrid/unmeasured models only when close
    uncertainty_penalty = 3.0 if confidence == "low" else (1.0 if confidence == "medium" else 0.0)
    # Prefer balanced responsiveness when CPU-only (avoid picking a sluggish 9B that barely fits over a smooth 4B/8B)
    perf_bonus = 6.0 if (chosen.memory.placement == "cpu_only" and perf_class == "balanced" and chosen.fit_status == "comfortable") else 0.0
    score = fit_bonus + quality_score + ctx_bonus + gpu_bonus + perf_bonus - uncertainty_penalty

    return HardwareModelEvaluation(
        model=model,
        hardware_fit=chosen.fit_status,
        meets_profile=meets_profile,
        recommended_num_ctx=chosen.num_ctx if meets_profile else None,
        suggested_context_range=suggested_range,
        memory_at_recommended_ctx=chosen.memory,
        context_profiles=profiles,
        performance_class=perf_class,
        performance_label=perf_label,
        confidence=confidence,
        reasons=reasons,
        warnings=list(dict.fromkeys(warnings)),
        score=score,
    )


def recommend_for_hardware(
    capability: HardwareCapability,
    candidates: list[CandidateModel],
    *,
    multitasking_profile: MultitaskingProfileId | str = DEFAULT_MULTITASKING_PROFILE,
    reserve_policy: ReservePolicy | None = None,
    context_profiles: tuple[int, ...] = DEFAULT_CONTEXT_PROFILES,
) -> dict[str, Any]:
    """System 1: Hardware-Based Model Recommendation Engine.

    Strictly independent of live free RAM, live available commit, or live free VRAM.
    Same HardwareCapability + same multitasking_profile + same candidates ALWAYS yields
    the exact same primary recommendation and ordering.
    """
    policy = reserve_policy or get_reserve_policy(multitasking_profile)
    effective_reserve = policy.compute_ram_reserve_bytes(capability.total_physical_ram_bytes)
    usable_budget = (
        max(0, capability.total_physical_ram_bytes - effective_reserve)
        if capability.total_physical_ram_bytes is not None
        else None
    )

    evaluations = [
        evaluate_model_for_hardware(candidate, capability, policy, context_profiles=context_profiles)
        for candidate in candidates
    ]

    # Stable deterministic sort (tie-break by name)
    comfortable = sorted(
        [ev for ev in evaluations if ev.hardware_fit == "comfortable"],
        key=lambda ev: (-ev.score, ev.model.name),
    )
    tight = sorted(
        [ev for ev in evaluations if ev.hardware_fit == "tight"],
        key=lambda ev: (-ev.score, ev.model.name),
    )

    recommended: HardwareModelEvaluation | None = None
    has_safe_fit = False
    closest_compromises: list[HardwareModelEvaluation] = []

    if comfortable:
        recommended = comfortable[0]
        has_safe_fit = True
    elif tight:
        recommended = tight[0]
        has_safe_fit = True
    else:
        # Never falsely label an unsuitable model as recommended!
        compatible = [ev for ev in evaluations if ev.hardware_fit != "incompatible"]
        closest_compromises = sorted(
            compatible,
            key=lambda ev: (
                ev.memory_at_recommended_ctx.estimated_system_ram_bytes,
                -(ev.model.quality_tier or 0),
                ev.model.name,
            ),
        )[:3]

    # Build ordered alternatives list (excluding primary recommendation)
    alternatives: list[HardwareModelEvaluation] = []
    if recommended is not None:
        other_fitting = [
            ev
            for ev in (comfortable + tight)
            if ev.model.name != recommended.model.name
        ]
        # Include top smaller / lighter options and distinct quality tiers
        alternatives = sorted(other_fitting, key=lambda ev: (-ev.score, ev.model.name))[:4]
        if not alternatives:
            # If only one model fits safely, show closest next step up for context
            alternatives = sorted(
                [ev for ev in evaluations if ev.model.name != recommended.model.name and ev.hardware_fit != "incompatible"],
                key=lambda ev: (ev.memory_at_recommended_ctx.total_model_bytes, ev.model.name),
            )[:2]

    why_selected: list[str] = []
    why_larger_not_recommended: list[str] = []

    if recommended is not None:
        why_selected = list(recommended.reasons)
        why_selected.append(
            f"Best overall quality-to-headroom balance under {policy.label} "
            f"(~{effective_reserve / GiB:.1f} GiB reserved for OS and other apps)."
        )
        rec_tier = recommended.model.quality_tier or 0
        larger = sorted(
            [
                ev
                for ev in evaluations
                if (ev.model.quality_tier or 0) > rec_tier
                and ev.model.name != recommended.model.name
            ],
            key=lambda ev: (ev.model.quality_tier or 0, ev.model.name),
        )
        for ev in larger[:3]:
            deficit = (
                abs(ev.context_profiles[0].headroom_bytes) / GiB
                if ev.context_profiles and ev.context_profiles[0].headroom_bytes is not None and ev.context_profiles[0].headroom_bytes < 0
                else None
            )
            if ev.hardware_fit == "exceeds_profile" and deficit is not None:
                why_larger_not_recommended.append(
                    f"{ev.model.display_name}: exceeds {policy.label} budget by ~{deficit:.1f} GiB "
                    f"(est. {ev.memory_at_recommended_ctx.total_model_bytes / GiB:.1f} GiB total memory)."
                )
            elif ev.hardware_fit in {"marginal", "tight"}:
                why_larger_not_recommended.append(
                    f"{ev.model.display_name}: leaves narrower headroom ({ev.hardware_fit}) under {policy.label}; "
                    f"may reduce responsiveness with other apps open."
                )
            else:
                why_larger_not_recommended.append(
                    f"{ev.model.display_name}: higher memory footprint ({ev.memory_at_recommended_ctx.total_model_bytes / GiB:.1f} GiB) "
                    f"or greater estimation uncertainty ({ev.confidence} confidence)."
                )
    else:
        why_selected.append(
            f"No candidate model meets the {policy.label} reserve target "
            f"(~{effective_reserve / GiB:.1f} GiB reserved for OS and other apps)."
        )
        if capability.total_physical_ram_bytes is None:
            why_selected.append("Total physical RAM could not be detected on this system.")

    all_sorted = sorted(
        evaluations,
        key=lambda ev: (-ev.score, ev.model.name),
    )

    warnings: list[str] = list(capability.warnings)
    if capability.primary_gpu and capability.primary_gpu.gpu_type == "integrated":
        warnings.append(
            f"Integrated GPU detected ({capability.primary_gpu.name}); shared system memory is not counted as dedicated VRAM or extra RAM."
        )
    if capability.total_physical_ram_bytes is None:
        warnings.append("Hardware RAM capacity is unavailable; recommendations are conservative estimates.")

    return {
        "calculated_at": _utc_now_iso(),
        "multitasking_profile": policy.id,
        "reserve_policy": policy.to_dict(capability.total_physical_ram_bytes),
        "available_multitasking_profiles": list_reserve_policies(capability.total_physical_ram_bytes),
        "usable_ram_budget_bytes": usable_budget,
        "has_safe_fit": has_safe_fit,
        "recommended": recommended.to_dict() if recommended else None,
        "alternatives": [ev.to_dict() for ev in alternatives],
        "closest_compromises": [ev.to_dict() for ev in closest_compromises],
        "why_selected": why_selected,
        "why_larger_not_recommended": why_larger_not_recommended,
        "available_context_profiles": list(context_profiles),
        "models": [ev.to_dict() for ev in all_sorted],
        "warnings": list(dict.fromkeys(warnings)),
    }


def evaluate_runtime_fit(
    model: CandidateModel | None,
    model_name: str | None,
    num_ctx: int,
    capability: HardwareCapability,
    availability: ResourceAvailability,
    *,
    ollama_available: bool,
    loaded_models: list[dict[str, Any]] | None = None,
    policy: ReservePolicy | None = None,
) -> dict[str, Any]:
    """System 2: Independent Live Runtime Fit Monitor.

    Evaluates whether the user's *selected* model + context can run safely right now.
    Statuses: "ready" | "constrained" | "insufficient_now" | "runtime_unavailable".
    Never modifies the selected model or hardware-based recommendation.
    """
    active_policy = policy or get_reserve_policy(DEFAULT_MULTITASKING_PROFILE)
    reasons: list[str] = []
    suggestions: list[str] = []
    loaded_list = loaded_models or []

    if not ollama_available:
        reasons.append("Ollama is not reachable right now.")
        suggestions.append("Start the Ollama application, then click Refresh Live Status.")
        return {
            "measured_at": availability.measured_at,
            "model": model_name,
            "num_ctx": num_ctx,
            "status": "runtime_unavailable",
            "status_label": "Runtime Unavailable",
            "is_installed": False,
            "ollama_available": False,
            "reasons": reasons,
            "suggestions": suggestions,
            "estimated_total_bytes": None,
            "delta_ram_needed_bytes": None,
            "ram_headroom_bytes": None,
            "commit_headroom_bytes": None,
            "memory": None,
            "loaded_models": loaded_list,
            "resource_availability": availability.to_dict(),
        }

    if model is None:
        reasons.append(
            f"Selected model '{model_name or 'none'}' is not installed or recognized in the catalog."
        )
        suggestions.append("Download the model or select an installed model from Section A.")
        return {
            "measured_at": availability.measured_at,
            "model": model_name,
            "num_ctx": num_ctx,
            "status": "runtime_unavailable",
            "status_label": "Runtime Unavailable",
            "is_installed": False,
            "ollama_available": True,
            "reasons": reasons,
            "suggestions": suggestions,
            "estimated_total_bytes": None,
            "delta_ram_needed_bytes": None,
            "ram_headroom_bytes": None,
            "commit_headroom_bytes": None,
            "memory": None,
            "loaded_models": loaded_list,
            "resource_availability": availability.to_dict(),
        }

    if not model.is_installed:
        reasons.append(
            f"Selected model '{model.name}' is not installed in Ollama yet."
        )
        suggestions.append("Confirm and download this model, or choose an installed alternative.")
        return {
            "measured_at": availability.measured_at,
            "model": model.name,
            "num_ctx": num_ctx,
            "status": "runtime_unavailable",
            "status_label": "Runtime Unavailable",
            "is_installed": False,
            "ollama_available": True,
            "reasons": reasons,
            "suggestions": suggestions,
            "estimated_total_bytes": None,
            "delta_ram_needed_bytes": None,
            "ram_headroom_bytes": None,
            "commit_headroom_bytes": None,
            "memory": None,
            "loaded_models": loaded_list,
            "resource_availability": availability.to_dict(),
        }

    mem = estimate_memory_for_hardware(model, num_ctx, capability, active_policy)
    # Attach measured /api/ps runtime memory when this model is already loaded
    loaded_size = model.loaded_size_bytes if model.is_loaded else None
    loaded_vram = model.loaded_vram_bytes if model.is_loaded else None

    effective_ram_needed = mem.estimated_system_ram_bytes
    if model.is_loaded and loaded_size is not None:
        already_resident_ram = max(0, loaded_size - (loaded_vram or 0))
        effective_ram_needed = max(0, mem.estimated_system_ram_bytes - already_resident_ram)
        reasons.append(
            f"Model is currently loaded in Ollama ({loaded_size / GiB:.2f} GiB resident)."
        )

    ram_headroom: int | None = None
    commit_headroom: int | None = None
    vram_headroom: int | None = None

    if availability.available_physical_ram_bytes is not None:
        ram_headroom = availability.available_physical_ram_bytes - effective_ram_needed
        if ram_headroom < 0:
            reasons.append(
                f"Needs ~{effective_ram_needed / GiB:.1f} GiB additional free RAM, "
                f"but only ~{availability.available_physical_ram_bytes / GiB:.1f} GiB is currently free."
            )
        elif ram_headroom < int(1.5 * GiB):
            reasons.append(
                f"Low free RAM headroom (~{ram_headroom / GiB:.1f} GiB left after loading)."
            )

    if availability.available_commit_bytes is not None:
        commit_headroom = availability.available_commit_bytes - effective_ram_needed
        if commit_headroom < 0:
            reasons.append(
                f"Exceeds current available Windows/system commit memory (~{availability.available_commit_bytes / GiB:.1f} GiB free commit)."
            )
        elif commit_headroom < int(1.5 * GiB):
            reasons.append(
                f"Tight system commit headroom (~{commit_headroom / GiB:.1f} GiB left after loading)."
            )

    if mem.estimated_vram_bytes > 0 and availability.available_vram_bytes is not None:
        vram_headroom = availability.available_vram_bytes - mem.estimated_vram_bytes
        if vram_headroom < 0:
            reasons.append(
                f"Estimated VRAM ({mem.estimated_vram_bytes / GiB:.1f} GiB) exceeds currently free VRAM "
                f"(~{availability.available_vram_bytes / GiB:.1f} GiB); Ollama will spill layers into system RAM."
            )

    if (ram_headroom is not None and ram_headroom < 0) or (commit_headroom is not None and commit_headroom < 0):
        status = "insufficient_now"
        status_label = "Insufficient Now"
        suggestions.append("Close memory-heavy background apps (browsers, IDEs, containers) and refresh.")
        if num_ctx > 2048:
            suggestions.append(f"Reduce context allocation from {_format_ctx_label(num_ctx)} to a smaller size.")
    elif (
        (ram_headroom is not None and ram_headroom < int(1.5 * GiB))
        or (commit_headroom is not None and commit_headroom < int(1.5 * GiB))
        or (vram_headroom is not None and vram_headroom < 0)
    ):
        status = "constrained"
        status_label = "Constrained"
        suggestions.append("Model can load, though closing heavy apps or lowering context will improve responsiveness.")
    elif availability.available_physical_ram_bytes is None and availability.available_commit_bytes is None:
        status = "constrained"
        status_label = "Constrained"
        reasons.append("Live free memory metrics are unavailable on this platform.")
    else:
        status = "ready"
        status_label = "Ready"
        reasons.append(
            f"Sufficient free RAM and system commit available for {model.display_name} at {_format_ctx_label(num_ctx)} context."
        )

    mem_dict = mem.to_dict()
    mem_dict["loaded_size_bytes"] = loaded_size
    mem_dict["loaded_vram_bytes"] = loaded_vram

    return {
        "measured_at": availability.measured_at,
        "model": model.name,
        "num_ctx": num_ctx,
        "status": status,
        "status_label": status_label,
        "is_installed": True,
        "ollama_available": True,
        "reasons": list(dict.fromkeys(reasons)),
        "suggestions": list(dict.fromkeys(suggestions)),
        "estimated_total_bytes": mem.total_model_bytes,
        "delta_ram_needed_bytes": effective_ram_needed,
        "ram_headroom_bytes": ram_headroom,
        "commit_headroom_bytes": commit_headroom,
        "memory": mem_dict,
        "loaded_models": loaded_list,
        "resource_availability": availability.to_dict(),
    }


def build_manager_report(
    capability: HardwareCapability,
    availability: ResourceAvailability,
    candidates: list[CandidateModel],
    *,
    multitasking_profile: MultitaskingProfileId | str = DEFAULT_MULTITASKING_PROFILE,
    current_model: str | None = None,
    current_num_ctx: int = 4096,
    ollama_available: bool = True,
    loaded_models: list[dict[str, Any]] | None = None,
    context_profiles: tuple[int, ...] = DEFAULT_CONTEXT_PROFILES,
) -> dict[str, Any]:
    """Combine the two independent systems into one API payload without coupling their logic."""
    policy = get_reserve_policy(multitasking_profile)

    # System 1: Hardware-based recommendation (receives NO live availability!)
    hardware_recommendation = recommend_for_hardware(
        capability,
        candidates,
        multitasking_profile=policy.id,
        reserve_policy=policy,
        context_profiles=context_profiles,
    )

    # System 2: Independent live runtime fit monitor for the user's selected model
    selected_candidate = next(
        (c for c in candidates if current_model and c.name.lower() == current_model.lower()),
        None,
    )
    runtime_fit = evaluate_runtime_fit(
        selected_candidate,
        current_model,
        current_num_ctx,
        capability,
        availability,
        ollama_available=ollama_available,
        loaded_models=loaded_models,
        policy=policy,
    )

    return {
        "calculated_at": _utc_now_iso(),
        "ollama_available": ollama_available,
        "hardware_capability": capability.to_dict(),
        "hardware_recommendation": hardware_recommendation,
        "runtime_fit": runtime_fit,
        "current_configuration": {
            "model": current_model,
            "num_ctx": current_num_ctx,
            "multitasking_profile": policy.id,
            "is_installed": selected_candidate.is_installed if selected_candidate else False,
            "runtime_status": runtime_fit["status"],
        },
    }
