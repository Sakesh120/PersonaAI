from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.hardware_service import (
    GpuInfo,
    HardwareCapability,
    HardwareService,
    ResourceAvailability,
    _classify_gpu,
    _select_primary_gpu,
    hardware_service,
)

GiB = 1024 * 1024 * 1024
MiB = 1024 * 1024


class _FakeProvider:
    def __init__(self) -> None:
        self.cap_calls = 0
        self.avail_calls = 0
        self.free_ram = 6 * GiB

    def detect_capability(self) -> HardwareCapability:
        self.cap_calls += 1
        return HardwareCapability(
            os_name="Windows",
            os_version="10.0.26200",
            os_release="11",
            architecture="AMD64",
            cpu_model="Test CPU",
            logical_processors=8,
            total_physical_ram_bytes=16 * GiB,
            commit_limit_bytes=18 * GiB,
            gpus=[],
            primary_gpu=None,
            has_discrete_gpu=None,
            unavailable_fields=["primary_gpu"],
        )

    def detect_availability(self) -> ResourceAvailability:
        self.avail_calls += 1
        return ResourceAvailability(
            available_physical_ram_bytes=self.free_ram,
            used_physical_ram_bytes=16 * GiB - self.free_ram,
            memory_load_pct=62,
            commit_limit_bytes=18 * GiB,
            available_commit_bytes=5 * GiB,
            used_commit_bytes=13 * GiB,
            available_vram_bytes=None,
            unavailable_fields=["available_vram_bytes"],
        )


class HardwareServiceTests(unittest.TestCase):
    def test_caches_static_capability_but_refreshes_dynamic_availability(self) -> None:
        provider = _FakeProvider()
        svc = HardwareService(provider=provider, static_ttl_seconds=3600)

        first = svc.get_report()
        provider.free_ram = 4 * GiB
        second = svc.get_report()
        refreshed = svc.get_report(refresh_static=True)

        self.assertFalse(first.static_cached)
        self.assertTrue(second.static_cached)
        self.assertFalse(refreshed.static_cached)
        self.assertEqual(provider.cap_calls, 2)
        self.assertEqual(provider.avail_calls, 3)
        self.assertEqual(first.resource_availability.available_physical_ram_bytes, 6 * GiB)
        self.assertEqual(second.resource_availability.available_physical_ram_bytes, 4 * GiB)

    def test_missing_gpu_uses_none_never_zero(self) -> None:
        provider = _FakeProvider()
        svc = HardwareService(provider=provider)
        report = svc.get_report()
        payload = report.to_dict()

        self.assertIsNone(payload["hardware_capability"]["primary_gpu"])
        self.assertIsNone(payload["hardware_capability"]["has_discrete_gpu"])
        self.assertIsNone(payload["resource_availability"]["available_vram_bytes"])
        self.assertIn("primary_gpu", payload["hardware_capability"]["unavailable_fields"])
        self.assertIn("available_vram_bytes", payload["resource_availability"]["unavailable_fields"])

    def test_gpu_classification_distinguishes_integrated_discrete_and_software(self) -> None:
        self.assertEqual(
            _classify_gpu("Microsoft Basic Render Driver", 0x1414, 0, True),
            "software",
        )
        self.assertEqual(
            _classify_gpu("Intel(R) Iris(R) Xe Graphics", 0x8086, 128 * MiB, False),
            "integrated",
        )
        self.assertEqual(
            _classify_gpu("NVIDIA GeForce RTX 4060 Laptop GPU", 0x10DE, 8 * GiB, False),
            "discrete",
        )

        primary = _select_primary_gpu(
            [
                GpuInfo(name="Microsoft Basic Render Driver", gpu_type="software", is_software_adapter=True),
                GpuInfo(name="Intel Iris Xe", gpu_type="integrated", dedicated_vram_bytes=128 * MiB),
                GpuInfo(name="RTX 4060", gpu_type="discrete", dedicated_vram_bytes=8 * GiB),
            ]
        )
        self.assertIsNotNone(primary)
        self.assertEqual(primary.name, "RTX 4060")

    def test_live_host_hardware_detection_returns_valid_separated_report(self) -> None:
        report = hardware_service.get_report(refresh_static=True)
        cap = report.hardware_capability
        avail = report.resource_availability

        self.assertIsNotNone(cap.os_name)
        self.assertIsNotNone(cap.total_physical_ram_bytes)
        self.assertGreater(cap.total_physical_ram_bytes, 0)
        self.assertIsNotNone(cap.logical_processors)
        self.assertGreater(cap.logical_processors, 0)
        if sys.platform == "win32":
            self.assertIsNotNone(avail.available_physical_ram_bytes)
            self.assertIsNotNone(avail.commit_limit_bytes)
            self.assertIsNotNone(avail.available_commit_bytes)


if __name__ == "__main__":
    unittest.main()
