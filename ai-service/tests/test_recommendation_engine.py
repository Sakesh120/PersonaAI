from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.hardware_service import GpuInfo, HardwareCapability, ResourceAvailability
from app.services.model_catalog import (
    CatalogModel,
    ModelArchitectureParams,
    ModelCatalog,
    default_catalog,
)
from app.services.recommendation_engine import (
    build_candidate_models,
    build_manager_report,
    estimate_memory_for_hardware,
    evaluate_model_context_for_hardware,
    evaluate_runtime_fit,
    recommend_for_hardware,
)
from app.services.reserve_policy import (
    DEFAULT_RESERVE_POLICIES,
    get_reserve_policy,
    normalize_multitasking_profile,
)
from app.services.runtime_config import RuntimeConfigManager

GiB = 1024 * 1024 * 1024
MiB = 1024 * 1024


def _make_cap(
    total_ram_gib: float | None,
    *,
    commit_gib: float | None = None,
    gpu: GpuInfo | None = None,
    has_discrete: bool | None = None,
    unified: bool = False,
) -> HardwareCapability:
    return HardwareCapability(
        os_name="Windows",
        os_version="10.0.26200",
        os_release="11",
        architecture="AMD64",
        cpu_model="Test CPU",
        logical_processors=8,
        total_physical_ram_bytes=int(total_ram_gib * GiB) if total_ram_gib is not None else None,
        commit_limit_bytes=int(commit_gib * GiB) if commit_gib is not None else None,
        gpus=[gpu] if gpu else [],
        primary_gpu=gpu,
        has_discrete_gpu=has_discrete,
        is_unified_memory=unified,
    )


def _make_avail(
    free_ram_gib: float | None,
    *,
    free_commit_gib: float | None = None,
    commit_limit_gib: float | None = None,
    free_vram_gib: float | None = None,
) -> ResourceAvailability:
    return ResourceAvailability(
        available_physical_ram_bytes=int(free_ram_gib * GiB) if free_ram_gib is not None else None,
        used_physical_ram_bytes=None,
        memory_load_pct=None,
        commit_limit_bytes=int(commit_limit_gib * GiB) if commit_limit_gib is not None else None,
        available_commit_bytes=int(free_commit_gib * GiB) if free_commit_gib is not None else None,
        used_commit_bytes=None,
        available_vram_bytes=int(free_vram_gib * GiB) if free_vram_gib is not None else None,
    )


class RecommendationRefactorTests(unittest.TestCase):
    def test_01_same_hardware_and_profile_produce_same_recommendation(self) -> None:
        cap = _make_cap(16, has_discrete=False)
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)

        first = recommend_for_hardware(cap, candidates, multitasking_profile="balanced")
        second = recommend_for_hardware(cap, candidates, multitasking_profile="balanced")

        self.assertEqual(first["recommended"]["name"], second["recommended"]["name"])
        self.assertEqual(
            [m["name"] for m in first["alternatives"]],
            [m["name"] for m in second["alternatives"]],
        )

    def test_02_changing_available_ram_does_not_change_primary_recommendation(self) -> None:
        igpu = GpuInfo(
            name="Intel(R) Iris(R) Xe Graphics",
            vendor="Intel",
            gpu_type="integrated",
            dedicated_vram_bytes=128 * MiB,
            shared_system_memory_bytes=8 * GiB,
        )
        cap = _make_cap(16, commit_gib=18, gpu=igpu, has_discrete=False)
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)

        report_plenty = build_manager_report(
            cap,
            _make_avail(11.0, free_commit_gib=12.0),
            candidates,
            multitasking_profile="balanced",
            current_model="qwen3:4b",
            current_num_ctx=4096,
            ollama_available=True,
        )
        report_pressure = build_manager_report(
            cap,
            _make_avail(2.0, free_commit_gib=1.8),
            candidates,
            multitasking_profile="balanced",
            current_model="qwen3:4b",
            current_num_ctx=4096,
            ollama_available=True,
        )

        # Primary hardware-based recommendation MUST remain identical!
        self.assertEqual(
            report_plenty["hardware_recommendation"]["recommended"]["name"],
            report_pressure["hardware_recommendation"]["recommended"]["name"],
        )

    def test_03_changing_multitasking_profiles_changes_reserve_and_can_change_recommendation(self) -> None:
        cap = _make_cap(15.7, has_discrete=False)
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)

        light = recommend_for_hardware(cap, candidates, multitasking_profile="light")
        balanced = recommend_for_hardware(cap, candidates, multitasking_profile="balanced")
        heavy = recommend_for_hardware(cap, candidates, multitasking_profile="heavy")

        self.assertLess(
            light["reserve_policy"]["effective_ram_reserve_bytes"],
            balanced["reserve_policy"]["effective_ram_reserve_bytes"],
        )
        self.assertLess(
            balanced["reserve_policy"]["effective_ram_reserve_bytes"],
            heavy["reserve_policy"]["effective_ram_reserve_bytes"],
        )
        self.assertGreaterEqual(
            light["recommended"]["memory"]["total_model_bytes"],
            heavy["recommended"]["memory"]["total_model_bytes"],
        )
        self.assertNotEqual(light["recommended"]["name"], heavy["recommended"]["name"])

    def test_04_different_quantization_variants_produce_different_estimates(self) -> None:
        cap = _make_cap(16, has_discrete=False)
        policy = get_reserve_policy("balanced")
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)

        q4 = next(c for c in candidates if c.name == "qwen3:4b")
        q8 = next(c for c in candidates if c.name == "qwen3:4b-q8_0")

        mem_q4 = estimate_memory_for_hardware(q4, 4096, cap, policy)
        mem_q8 = estimate_memory_for_hardware(q8, 4096, cap, policy)

        self.assertGreater(mem_q8.download_size_bytes, mem_q4.download_size_bytes)
        self.assertGreater(mem_q8.weights_bytes, mem_q4.weights_bytes)
        self.assertGreater(mem_q8.runtime_memory_bytes, mem_q4.runtime_memory_bytes)
        # Same base architecture at same context -> same KV cache
        self.assertEqual(mem_q8.kv_cache_bytes, mem_q4.kv_cache_bytes)

    def test_05_different_context_sizes_produce_different_kv_cache_estimates(self) -> None:
        cap = _make_cap(16, has_discrete=False)
        policy = get_reserve_policy("balanced")
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)
        model = next(c for c in candidates if c.name == "qwen3:4b")

        c2k = evaluate_model_context_for_hardware(model, 2048, cap, policy)
        c4k = evaluate_model_context_for_hardware(model, 4096, cap, policy)
        c8k = evaluate_model_context_for_hardware(model, 8192, cap, policy)
        c16k = evaluate_model_context_for_hardware(model, 16384, cap, policy)

        self.assertLess(c2k.memory.kv_cache_bytes, c4k.memory.kv_cache_bytes)
        self.assertLess(c4k.memory.kv_cache_bytes, c8k.memory.kv_cache_bytes)
        self.assertLess(c8k.memory.kv_cache_bytes, c16k.memory.kv_cache_bytes)

    def test_06_integrated_gpu_shared_memory_not_counted_as_dedicated_vram(self) -> None:
        igpu = GpuInfo(
            name="Intel(R) Iris(R) Xe Graphics",
            vendor="Intel",
            gpu_type="integrated",
            dedicated_vram_bytes=128 * MiB,
            shared_system_memory_bytes=8 * GiB,
            vram_provenance="measured",
        )
        cap = _make_cap(16, gpu=igpu, has_discrete=False)
        policy = get_reserve_policy("balanced")
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)
        model = next(c for c in candidates if c.name == "qwen3:4b")

        mem = estimate_memory_for_hardware(model, 4096, cap, policy)
        self.assertEqual(mem.placement, "cpu_only")
        self.assertEqual(mem.estimated_vram_bytes, 0)
        self.assertEqual(mem.estimated_system_ram_bytes, mem.total_model_bytes)

    def test_07_unknown_hardware_information_is_handled_safely(self) -> None:
        unknown_cap = _make_cap(None, gpu=None, has_discrete=None)
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)
        rec = recommend_for_hardware(unknown_cap, candidates, multitasking_profile="balanced")

        self.assertFalse(rec["has_safe_fit"])
        self.assertIsNone(rec["recommended"])
        self.assertTrue(len(rec["closest_compromises"]) > 0)
        self.assertTrue(any("unavailable" in w.lower() for w in rec["warnings"]))

    def test_08_no_suitable_model_produces_honest_no_safe_fit_result(self) -> None:
        tiny_cap = _make_cap(4.0, has_discrete=False)
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)
        rec = recommend_for_hardware(tiny_cap, candidates, multitasking_profile="heavy")

        self.assertFalse(rec["has_safe_fit"])
        self.assertIsNone(rec["recommended"])
        self.assertGreater(len(rec["closest_compromises"]), 0)

    def test_09_download_size_and_runtime_memory_and_context_memory_are_separate(self) -> None:
        cap = _make_cap(16, has_discrete=False)
        policy = get_reserve_policy("balanced")
        candidates = build_candidate_models([], catalog=default_catalog, include_catalog=True)
        model = next(c for c in candidates if c.name == "qwen3:4b")

        mem = estimate_memory_for_hardware(model, 4096, cap, policy)
        self.assertGreater(mem.runtime_memory_bytes, mem.download_size_bytes)
        self.assertGreater(mem.kv_cache_bytes, 0)
        self.assertEqual(mem.total_model_bytes, mem.runtime_memory_bytes + mem.kv_cache_bytes)

    def test_10_live_runtime_fit_changes_independently_of_primary_recommendation(self) -> None:
        cap = _make_cap(16, commit_gib=18, has_discrete=False)
        installed = [
            {
                "name": "qwen3:4b",
                "size": int(2.5 * GiB),
                "details": {"parameter_size": "4B", "quantization_level": "Q4_K_M", "family": "qwen3"},
            }
        ]
        candidates = build_candidate_models(installed, catalog=default_catalog, include_catalog=True)

        ready_report = build_manager_report(
            cap,
            _make_avail(10.0, free_commit_gib=10.0),
            candidates,
            multitasking_profile="balanced",
            current_model="qwen3:4b",
            current_num_ctx=4096,
            ollama_available=True,
        )
        constrained_report = build_manager_report(
            cap,
            _make_avail(4.6, free_commit_gib=4.6),
            candidates,
            multitasking_profile="balanced",
            current_model="qwen3:4b",
            current_num_ctx=4096,
            ollama_available=True,
        )
        insufficient_report = build_manager_report(
            cap,
            _make_avail(2.0, free_commit_gib=1.5),
            candidates,
            multitasking_profile="balanced",
            current_model="qwen3:4b",
            current_num_ctx=4096,
            ollama_available=True,
        )
        offline_report = build_manager_report(
            cap,
            _make_avail(10.0, free_commit_gib=10.0),
            candidates,
            multitasking_profile="balanced",
            current_model="qwen3:4b",
            current_num_ctx=4096,
            ollama_available=False,
        )

        # Runtime statuses change independently as live conditions change
        self.assertEqual(ready_report["runtime_fit"]["status"], "ready")
        self.assertEqual(constrained_report["runtime_fit"]["status"], "constrained")
        self.assertEqual(insufficient_report["runtime_fit"]["status"], "insufficient_now")
        self.assertEqual(offline_report["runtime_fit"]["status"], "runtime_unavailable")

        # Hardware recommendation MUST stay identical across all 4 live states!
        names = {
            ready_report["hardware_recommendation"]["recommended"]["name"],
            constrained_report["hardware_recommendation"]["recommended"]["name"],
            insufficient_report["hardware_recommendation"]["recommended"]["name"],
            offline_report["hardware_recommendation"]["recommended"]["name"],
        }
        self.assertEqual(len(names), 1)

    def test_12_safe_runtime_config_switch_does_not_mutate_in_flight_snapshot(self) -> None:
        mgr = RuntimeConfigManager(model="qwen3.5:9b", num_ctx=4096, multitasking_profile="balanced")
        with mgr.acquire_generation() as active_cfg:
            result = mgr.update(model="qwen3:4b", num_ctx=2048, multitasking_profile="heavy", source="user")
            self.assertFalse(result["applied_immediately"])
            self.assertEqual(result["pending_active_generations"], 1)
            self.assertEqual(active_cfg.model, "qwen3.5:9b")
            self.assertEqual(active_cfg.num_ctx, 4096)
            self.assertEqual(active_cfg.multitasking_profile, "balanced")

        with mgr.acquire_generation() as next_cfg:
            self.assertEqual(next_cfg.model, "qwen3:4b")
            self.assertEqual(next_cfg.num_ctx, 2048)
            self.assertEqual(next_cfg.multitasking_profile, "heavy")

    def test_catalog_extensibility_and_no_fake_tps_claims(self) -> None:
        cat = ModelCatalog()
        cat.register(
            CatalogModel(
                name="llama3.2:3b",
                display_name="Llama 3.2 3B",
                family="llama",
                architecture="llama",
                parameters_b=3.2,
                quantization="Q4_K_M",
                approx_file_size_bytes=int(2.0 * GiB),
                context_length_max=131072,
                quality_tier=32,
                arch_params=ModelArchitectureParams(
                    num_layers=28,
                    num_kv_heads=8,
                    num_attention_heads=24,
                    head_dim=128,
                    provenance="heuristic_estimate",
                ),
            )
        )
        cap = _make_cap(16, has_discrete=False)
        candidates = build_candidate_models([], catalog=cat, include_catalog=True)
        rec = recommend_for_hardware(cap, candidates, multitasking_profile="balanced")
        self.assertEqual(rec["recommended"]["name"], "llama3.2:3b")
        self.assertIn(
            rec["recommended"]["performance_class"],
            {"lightweight_responsive", "balanced", "heavy_slower"},
        )
        self.assertNotIn("tokens_per_second", rec["recommended"])

    def test_reserve_policy_validation_and_runtime_fit_offline_check(self) -> None:
        self.assertEqual(normalize_multitasking_profile("Heavy"), "heavy")
        self.assertIn("balanced", DEFAULT_RESERVE_POLICIES)
        with self.assertRaises(ValueError):
            normalize_multitasking_profile("extreme")

        cap = _make_cap(16, has_discrete=False)
        avail = _make_avail(8.0, free_commit_gib=8.0)
        fit = evaluate_runtime_fit(None, "missing:model", 4096, cap, avail, ollama_available=True)
        self.assertEqual(fit["status"], "runtime_unavailable")


if __name__ == "__main__":
    unittest.main()
