from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.routes import models as models_route
from app.services.hardware_service import HardwareCapability, HardwareReport, ResourceAvailability
from app.services.runtime_config import runtime_config

GiB = 1024 * 1024 * 1024


def _mock_hw_report(free_ram_gib: float = 6.0, free_commit_gib: float = 5.5) -> HardwareReport:
    return HardwareReport(
        hardware_capability=HardwareCapability(
            os_name="Windows",
            os_version="10.0.26200",
            os_release="11",
            architecture="AMD64",
            cpu_model="Test CPU",
            logical_processors=8,
            total_physical_ram_bytes=16 * GiB,
            commit_limit_bytes=18 * GiB,
            has_discrete_gpu=False,
        ),
        resource_availability=ResourceAvailability(
            available_physical_ram_bytes=int(free_ram_gib * GiB),
            used_physical_ram_bytes=int((16 - free_ram_gib) * GiB),
            memory_load_pct=62,
            commit_limit_bytes=18 * GiB,
            available_commit_bytes=int(free_commit_gib * GiB),
            used_commit_bytes=int((18 - free_commit_gib) * GiB),
        ),
        static_cached=True,
    )


class ModelsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        runtime_config.update(
            model="qwen3.5:9b",
            num_ctx=4096,
            multitasking_profile="balanced",
            source="env_default",
            warning=None,
        )

    def test_recommendations_degrade_gracefully_when_ollama_offline(self) -> None:
        with (
            patch.object(models_route.hardware_service, "get_report", return_value=_mock_hw_report()),
            patch.object(models_route, "list_installed_models", side_effect=requests.ConnectionError("refused")),
        ):
            result = models_route.get_recommendations(
                refresh_hardware=False,
                include_catalog=True,
                multitasking_profile="balanced",
            )

        self.assertFalse(result["ollama_available"])
        self.assertIsNotNone(result["hardware_recommendation"]["recommended"])
        self.assertEqual(result["runtime_fit"]["status"], "runtime_unavailable")
        self.assertEqual(result["current_configuration"]["model"], "qwen3.5:9b")

    def test_preserves_selected_model_when_missing_from_ollama(self) -> None:
        runtime_config.update(model="qwen3.5:9b", num_ctx=4096, source="user")
        installed = [
            {
                "name": "qwen3:4b",
                "size": int(2.5 * GiB),
                "digest": "abc",
                "details": {"parameter_size": "4B", "quantization_level": "Q4_K_M", "family": "qwen3"},
            }
        ]
        with (
            patch.object(models_route.hardware_service, "get_report", return_value=_mock_hw_report()),
            patch.object(models_route, "list_installed_models", return_value=installed),
            patch.object(models_route, "get_loaded_models", return_value=[]),
            patch.object(models_route, "get_model_details", return_value={"capabilities": ["completion"], "model_info": {}}),
        ):
            result = models_route.get_recommendations(
                refresh_hardware=False,
                include_catalog=True,
                multitasking_profile="balanced",
            )

        self.assertEqual(result["current_configuration"]["model"], "qwen3.5:9b")
        self.assertFalse(result["current_configuration"]["is_installed"])
        self.assertEqual(result["runtime_fit"]["status"], "runtime_unavailable")

    def test_update_config_persists_profile_and_checks_runtime_fit(self) -> None:
        with (
            patch.object(models_route.hardware_service, "get_report", return_value=_mock_hw_report(free_ram_gib=8.0, free_commit_gib=8.0)),
            patch.object(models_route, "list_installed_models", return_value=[]),
            patch.object(models_route, "get_loaded_models", return_value=[]),
        ):
            response = models_route.update_runtime_config(
                models_route.UpdateConfigRequest(
                    model="qwen3:4b",
                    num_ctx=4096,
                    context_profile="balanced",
                    multitasking_profile="heavy",
                )
            )

        self.assertEqual(response["config"]["model"], "qwen3:4b")
        self.assertEqual(response["config"]["num_ctx"], 4096)
        self.assertEqual(response["config"]["multitasking_profile"], "heavy")
        self.assertTrue(response["config"]["applied_immediately"])
        self.assertIn("status", response["runtime_fit"])

    def test_runtime_fit_endpoint_reports_insufficient_now_independently(self) -> None:
        installed = [
            {
                "name": "qwen3.5:9b",
                "size": int(6.6 * GiB),
                "digest": "def",
                "details": {"parameter_size": "9.7B", "quantization_level": "Q4_K_M", "family": "qwen35"},
            }
        ]
        with (
            patch.object(models_route.hardware_service, "get_report", return_value=_mock_hw_report(free_ram_gib=3.5, free_commit_gib=3.0)),
            patch.object(models_route, "list_installed_models", return_value=installed),
            patch.object(models_route, "get_loaded_models", return_value=[]),
            patch.object(models_route, "get_model_details", return_value={"capabilities": ["completion", "vision"], "model_info": {}}),
        ):
            fit = models_route.get_runtime_fit(model="qwen3.5:9b", num_ctx=8192)

        self.assertEqual(fit["status"], "insufficient_now")
        self.assertEqual(fit["status_label"], "Insufficient Now")
        self.assertTrue(len(fit["suggestions"]) > 0)


if __name__ == "__main__":
    unittest.main()
