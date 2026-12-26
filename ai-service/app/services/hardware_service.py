from __future__ import annotations

import ctypes
import logging
import os
import platform
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

logger = logging.getLogger("personaai.hardware")

MiB = 1024 * 1024
GiB = 1024 * 1024 * 1024


@dataclass(frozen=True)
class GpuInfo:
    name: str
    vendor: str | None = None
    gpu_type: str = "unknown"  # "discrete" | "integrated" | "software" | "unified" | "unknown"
    dedicated_vram_bytes: int | None = None
    shared_system_memory_bytes: int | None = None
    is_software_adapter: bool = False
    vram_provenance: str = "unavailable"  # "measured" | "unavailable"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HardwareCapability:
    """Static hardware specifications (what this computer can support)."""

    os_name: str | None
    os_version: str | None
    os_release: str | None
    architecture: str | None
    cpu_model: str | None
    logical_processors: int | None
    total_physical_ram_bytes: int | None
    commit_limit_bytes: int | None
    gpus: list[GpuInfo] = field(default_factory=list)
    primary_gpu: GpuInfo | None = None
    has_discrete_gpu: bool | None = None
    is_unified_memory: bool = False
    detection_platform: str = sys.platform
    detected_at: str = field(default_factory=lambda: _utc_now_iso())
    provenance: str = "measured"
    warnings: list[str] = field(default_factory=list)
    unavailable_fields: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "os_name": self.os_name,
            "os_version": self.os_version,
            "os_release": self.os_release,
            "architecture": self.architecture,
            "cpu_model": self.cpu_model,
            "logical_processors": self.logical_processors,
            "total_physical_ram_bytes": self.total_physical_ram_bytes,
            "commit_limit_bytes": self.commit_limit_bytes,
            "gpus": [gpu.to_dict() for gpu in self.gpus],
            "primary_gpu": self.primary_gpu.to_dict() if self.primary_gpu else None,
            "has_discrete_gpu": self.has_discrete_gpu,
            "is_unified_memory": self.is_unified_memory,
            "detection_platform": self.detection_platform,
            "detected_at": self.detected_at,
            "provenance": self.provenance,
            "warnings": list(self.warnings),
            "unavailable_fields": list(self.unavailable_fields),
        }


@dataclass(frozen=True)
class ResourceAvailability:
    """Dynamic resource availability (what is free right now)."""

    available_physical_ram_bytes: int | None
    used_physical_ram_bytes: int | None
    memory_load_pct: int | None
    commit_limit_bytes: int | None
    available_commit_bytes: int | None
    used_commit_bytes: int | None
    available_vram_bytes: int | None = None
    vram_availability_source: str | None = None
    measured_at: str = field(default_factory=lambda: _utc_now_iso())
    provenance: str = "measured"
    warnings: list[str] = field(default_factory=list)
    unavailable_fields: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HardwareReport:
    """Combined report strictly separating static capability from dynamic availability."""

    hardware_capability: HardwareCapability
    resource_availability: ResourceAvailability
    static_cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hardware_capability": self.hardware_capability.to_dict(),
            "resource_availability": self.resource_availability.to_dict(),
            "static_cached": self.static_cached,
        }


class HardwareProvider(Protocol):
    def detect_capability(self) -> HardwareCapability: ...
    def detect_availability(self) -> ResourceAvailability: ...


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _vendor_name_from_id(vendor_id: int) -> str | None:
    vendors = {
        0x10DE: "NVIDIA",
        0x1002: "AMD",
        0x1022: "AMD",
        0x8086: "Intel",
        0x1414: "Microsoft",
        0x106B: "Apple",
        0x5143: "Qualcomm",
    }
    return vendors.get(vendor_id)


def _classify_gpu(
    name: str,
    vendor_id: int | None,
    dedicated_vram_bytes: int | None,
    is_software: bool,
) -> str:
    if is_software:
        return "software"
    lowered = name.lower()
    if any(token in lowered for token in ("basic render", "llvmpipe", "swiftshader", "warp")):
        return "software"
    if dedicated_vram_bytes is not None and dedicated_vram_bytes >= GiB:
        return "discrete"
    if vendor_id == 0x10DE:
        # NVIDIA consumer/workstation GPUs are discrete unless explicitly virtual/unknown.
        return "discrete"
    if vendor_id == 0x8086 and any(token in lowered for token in ("arc",)):
        if dedicated_vram_bytes is not None and dedicated_vram_bytes >= 512 * MiB:
            return "discrete"
    if any(token in lowered for token in ("iris", "uhd", "hd graphics", "radeon(tm) graphics", "vega 8", "vega 7", "vega 3", "radeon 780m", "radeon 760m", "radeon 680m")):
        return "integrated"
    if dedicated_vram_bytes is not None and dedicated_vram_bytes <= 512 * MiB:
        return "integrated"
    return "unknown"


def _select_primary_gpu(gpus: list[GpuInfo]) -> GpuInfo | None:
    hardware_gpus = [gpu for gpu in gpus if not gpu.is_software_adapter and gpu.gpu_type != "software"]
    if not hardware_gpus:
        return None
    rank = {"discrete": 3, "unified": 2, "integrated": 1, "unknown": 0}
    return max(
        hardware_gpus,
        key=lambda gpu: (rank.get(gpu.gpu_type, 0), gpu.dedicated_vram_bytes or -1),
    )


def _probe_nvidia_smi() -> list[dict[str, Any]]:
    """Optional NVIDIA query for total & live free VRAM. Returns [] if unavailable."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return []
        entries: list[dict[str, Any]] = []
        for line in result.stdout.strip().splitlines():
            parts = [part.strip() for part in line.split(",")]
            if len(parts) < 3:
                continue
            name = parts[0]
            try:
                total_mib = float(parts[1])
                free_mib = float(parts[2])
            except ValueError:
                continue
            entries.append(
                {
                    "name": name,
                    "total_bytes": int(total_mib * MiB),
                    "free_bytes": int(free_mib * MiB),
                }
            )
        return entries
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return []


def _collect_unavailable_capability_fields(cap: dict[str, Any]) -> list[str]:
    fields_to_check = [
        "os_name",
        "os_version",
        "architecture",
        "cpu_model",
        "logical_processors",
        "total_physical_ram_bytes",
        "commit_limit_bytes",
        "primary_gpu",
    ]
    return [name for name in fields_to_check if cap.get(name) is None]


class WindowsHardwareProvider:
    """Windows hardware detection using kernel32, dxgi, winreg, and optional nvidia-smi."""

    def _query_memory_status(self) -> tuple[dict[str, int | None], list[str]]:
        warnings: list[str] = []
        result: dict[str, int | None] = {
            "total_phys": None,
            "avail_phys": None,
            "used_phys": None,
            "total_commit": None,
            "avail_commit": None,
            "used_commit": None,
            "memory_load_pct": None,
        }
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                warnings.append("GlobalMemoryStatusEx returned failure.")
                return result, warnings

            total_phys = int(stat.ullTotalPhys)
            avail_phys = int(stat.ullAvailPhys)
            total_commit = int(stat.ullTotalPageFile)
            avail_commit = int(stat.ullAvailPageFile)
            result = {
                "total_phys": total_phys,
                "avail_phys": avail_phys,
                "used_phys": max(0, total_phys - avail_phys),
                "total_commit": total_commit,
                "avail_commit": avail_commit,
                "used_commit": max(0, total_commit - avail_commit),
                "memory_load_pct": int(stat.dwMemoryLoad),
            }
        except Exception as error:
            logger.warning("Windows memory detection failed: %s", error)
            warnings.append(f"Memory detection failed: {error}")
        return result, warnings

    def _query_cpu_model(self) -> tuple[str | None, list[str]]:
        warnings: list[str] = []
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                cleaned = str(value).strip()
                if cleaned:
                    return cleaned, warnings
        except Exception as error:
            warnings.append(f"CPU registry lookup failed: {error}")
        fallback = platform.processor().strip()
        return (fallback or None), warnings

    def _query_dxgi_gpus(self) -> tuple[list[GpuInfo], list[str]]:
        warnings: list[str] = []
        gpus: list[GpuInfo] = []
        try:
            import ctypes.wintypes as w

            class LUID(ctypes.Structure):
                _fields_ = [("LowPart", w.DWORD), ("HighPart", w.LONG)]

            class DXGI_ADAPTER_DESC1(ctypes.Structure):
                _fields_ = [
                    ("Description", w.WCHAR * 128),
                    ("VendorId", w.UINT),
                    ("DeviceId", w.UINT),
                    ("SubSysId", w.UINT),
                    ("Revision", w.UINT),
                    ("DedicatedVideoMemory", ctypes.c_size_t),
                    ("DedicatedSystemMemory", ctypes.c_size_t),
                    ("SharedSystemMemory", ctypes.c_size_t),
                    ("AdapterLuid", LUID),
                    ("Flags", w.UINT),
                ]

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", w.DWORD),
                    ("Data2", w.WORD),
                    ("Data3", w.WORD),
                    ("Data4", w.BYTE * 8),
                ]

            dxgi = ctypes.windll.dxgi
            iid = GUID(
                0x770AAE78,
                0xF26F,
                0x4DBA,
                (w.BYTE * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
            )
            factory = ctypes.c_void_p()
            hr = dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory))
            if hr != 0 or not factory.value:
                warnings.append(f"DXGI CreateDXGIFactory1 failed (HRESULT 0x{hr & 0xFFFFFFFF:08x}).")
                return gpus, warnings

            vtbl = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            enum_fn = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, w.UINT, ctypes.POINTER(ctypes.c_void_p)
            )(vtbl[12])
            release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])

            try:
                index = 0
                while index < 16:
                    adapter = ctypes.c_void_p()
                    ahr = enum_fn(factory, index, ctypes.byref(adapter))
                    if ahr != 0 or not adapter.value:
                        break
                    avtbl = ctypes.cast(
                        adapter, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
                    ).contents
                    desc_fn = ctypes.WINFUNCTYPE(
                        ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(DXGI_ADAPTER_DESC1)
                    )(avtbl[10])
                    arelease_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(avtbl[2])
                    try:
                        desc = DXGI_ADAPTER_DESC1()
                        if desc_fn(adapter, ctypes.byref(desc)) == 0:
                            is_software = bool(desc.Flags & 0x2)
                            if not is_software:
                                name = desc.Description.strip() or "Unknown GPU"
                                vendor = _vendor_name_from_id(int(desc.VendorId))
                                dedicated = int(desc.DedicatedVideoMemory)
                                shared = int(desc.SharedSystemMemory)
                                gpu_type = _classify_gpu(
                                    name, int(desc.VendorId), dedicated, is_software
                                )
                                gpus.append(
                                    GpuInfo(
                                        name=name,
                                        vendor=vendor,
                                        gpu_type=gpu_type,
                                        dedicated_vram_bytes=dedicated,
                                        shared_system_memory_bytes=shared,
                                        is_software_adapter=False,
                                        vram_provenance="measured",
                                    )
                                )
                    finally:
                        arelease_fn(adapter)
                    index += 1
            finally:
                release_fn(factory)
        except Exception as error:
            logger.warning("DXGI GPU detection failed: %s", error)
            warnings.append(f"GPU detection via DXGI failed: {error}")

        if not gpus:
            nvidia_entries = _probe_nvidia_smi()
            for entry in nvidia_entries:
                gpus.append(
                    GpuInfo(
                        name=entry["name"],
                        vendor="NVIDIA",
                        gpu_type="discrete",
                        dedicated_vram_bytes=entry["total_bytes"],
                        shared_system_memory_bytes=None,
                        is_software_adapter=False,
                        vram_provenance="measured",
                    )
                )
        return gpus, warnings

    def detect_capability(self) -> HardwareCapability:
        warnings: list[str] = []
        mem, mem_warnings = self._query_memory_status()
        warnings.extend(mem_warnings)
        cpu_model, cpu_warnings = self._query_cpu_model()
        warnings.extend(cpu_warnings)
        gpus, gpu_warnings = self._query_dxgi_gpus()
        warnings.extend(gpu_warnings)

        if not gpus:
            warnings.append("No hardware GPU adapter detected; assuming CPU-only inference.")

        primary_gpu = _select_primary_gpu(gpus)
        has_discrete = (
            any(gpu.gpu_type == "discrete" for gpu in gpus) if gpus else None
        )
        os_name = platform.system() or None
        os_release = platform.release() or None
        os_version = platform.version() or None
        architecture = platform.machine() or None
        logical_processors = os.cpu_count()

        unavailable = _collect_unavailable_capability_fields(
            {
                "os_name": os_name,
                "os_version": os_version,
                "architecture": architecture,
                "cpu_model": cpu_model,
                "logical_processors": logical_processors,
                "total_physical_ram_bytes": mem["total_phys"],
                "commit_limit_bytes": mem["total_commit"],
                "primary_gpu": primary_gpu,
            }
        )

        return HardwareCapability(
            os_name=os_name,
            os_version=os_version,
            os_release=os_release,
            architecture=architecture,
            cpu_model=cpu_model,
            logical_processors=logical_processors,
            total_physical_ram_bytes=mem["total_phys"],
            commit_limit_bytes=mem["total_commit"],
            gpus=gpus,
            primary_gpu=primary_gpu,
            has_discrete_gpu=has_discrete,
            is_unified_memory=False,
            detection_platform="win32",
            warnings=warnings,
            unavailable_fields=unavailable,
        )

    def detect_availability(self) -> ResourceAvailability:
        warnings: list[str] = []
        mem, mem_warnings = self._query_memory_status()
        warnings.extend(mem_warnings)

        avail_vram: int | None = None
        vram_source: str | None = None
        nvidia_entries = _probe_nvidia_smi()
        if nvidia_entries:
            avail_vram = max(entry["free_bytes"] for entry in nvidia_entries)
            vram_source = "nvidia-smi"

        unavailable: list[str] = []
        if mem["avail_phys"] is None:
            unavailable.append("available_physical_ram_bytes")
        if mem["total_commit"] is None:
            unavailable.append("commit_limit_bytes")
        if mem["avail_commit"] is None:
            unavailable.append("available_commit_bytes")
        if avail_vram is None:
            unavailable.append("available_vram_bytes")

        return ResourceAvailability(
            available_physical_ram_bytes=mem["avail_phys"],
            used_physical_ram_bytes=mem["used_phys"],
            memory_load_pct=mem["memory_load_pct"],
            commit_limit_bytes=mem["total_commit"],
            available_commit_bytes=mem["avail_commit"],
            used_commit_bytes=mem["used_commit"],
            available_vram_bytes=avail_vram,
            vram_availability_source=vram_source,
            warnings=warnings,
            unavailable_fields=unavailable,
        )


class LinuxHardwareProvider:
    """Extensible Linux provider using /proc/meminfo, /proc/cpuinfo, and optional nvidia-smi."""

    def _read_meminfo(self) -> dict[str, int]:
        values: dict[str, int] = {}
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    parts = line.split(":")
                    if len(parts) != 2:
                        continue
                    key = parts[0].strip()
                    tokens = parts[1].strip().split()
                    if not tokens:
                        continue
                    try:
                        amount = int(tokens[0])
                        unit = tokens[1].lower() if len(tokens) > 1 else "b"
                        values[key] = amount * 1024 if unit == "kb" else amount
                    except ValueError:
                        continue
        except OSError:
            pass
        return values

    def _read_cpu_model(self) -> str | None:
        try:
            with open("/proc/cpuinfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.lower().startswith(("model name", "hardware")):
                        parts = line.split(":", 1)
                        if len(parts) == 2 and parts[1].strip():
                            return parts[1].strip()
        except OSError:
            pass
        fallback = platform.processor().strip()
        return fallback or None

    def _detect_gpus(self) -> list[GpuInfo]:
        return [
            GpuInfo(
                name=entry["name"],
                vendor="NVIDIA",
                gpu_type="discrete",
                dedicated_vram_bytes=entry["total_bytes"],
                vram_provenance="measured",
            )
            for entry in _probe_nvidia_smi()
        ]

    def detect_capability(self) -> HardwareCapability:
        meminfo = self._read_meminfo()
        gpus = self._detect_gpus()
        primary_gpu = _select_primary_gpu(gpus)
        total_phys = meminfo.get("MemTotal")
        commit_limit = meminfo.get("CommitLimit")
        cpu_model = self._read_cpu_model()
        warnings: list[str] = []
        if not gpus:
            warnings.append("No NVIDIA GPU detected via nvidia-smi; non-NVIDIA GPU VRAM unavailable on Linux.")
        cap_dict = {
            "os_name": platform.system() or None,
            "os_version": platform.version() or None,
            "architecture": platform.machine() or None,
            "cpu_model": cpu_model,
            "logical_processors": os.cpu_count(),
            "total_physical_ram_bytes": total_phys,
            "commit_limit_bytes": commit_limit,
            "primary_gpu": primary_gpu,
        }
        return HardwareCapability(
            os_name=cap_dict["os_name"],
            os_version=cap_dict["os_version"],
            os_release=platform.release() or None,
            architecture=cap_dict["architecture"],
            cpu_model=cpu_model,
            logical_processors=cap_dict["logical_processors"],
            total_physical_ram_bytes=total_phys,
            commit_limit_bytes=commit_limit,
            gpus=gpus,
            primary_gpu=primary_gpu,
            has_discrete_gpu=any(g.gpu_type == "discrete" for g in gpus) if gpus else None,
            is_unified_memory=False,
            detection_platform="linux",
            warnings=warnings,
            unavailable_fields=_collect_unavailable_capability_fields(cap_dict),
        )

    def detect_availability(self) -> ResourceAvailability:
        meminfo = self._read_meminfo()
        total_phys = meminfo.get("MemTotal")
        avail_phys = meminfo.get("MemAvailable")
        used_phys = max(0, total_phys - avail_phys) if total_phys is not None and avail_phys is not None else None
        load_pct = int(round((used_phys / total_phys) * 100)) if total_phys and used_phys is not None else None
        commit_limit = meminfo.get("CommitLimit")
        used_commit = meminfo.get("Committed_AS")
        avail_commit = max(0, commit_limit - used_commit) if commit_limit is not None and used_commit is not None else None
        nvidia = _probe_nvidia_smi()
        avail_vram = max(e["free_bytes"] for e in nvidia) if nvidia else None
        unavailable = []
        if avail_phys is None:
            unavailable.append("available_physical_ram_bytes")
        if commit_limit is None:
            unavailable.append("commit_limit_bytes")
        if avail_commit is None:
            unavailable.append("available_commit_bytes")
        if avail_vram is None:
            unavailable.append("available_vram_bytes")
        return ResourceAvailability(
            available_physical_ram_bytes=avail_phys,
            used_physical_ram_bytes=used_phys,
            memory_load_pct=load_pct,
            commit_limit_bytes=commit_limit,
            available_commit_bytes=avail_commit,
            used_commit_bytes=used_commit,
            available_vram_bytes=avail_vram,
            vram_availability_source="nvidia-smi" if nvidia else None,
            unavailable_fields=unavailable,
        )


class MacOSHardwareProvider:
    """Extensible macOS provider using sysctl."""

    def _sysctl(self, key: str) -> str | None:
        try:
            result = subprocess.run(
                ["sysctl", "-n", key],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            value = result.stdout.strip()
            return value if result.returncode == 0 and value else None
        except (FileNotFoundError, OSError, subprocess.SubprocessError):
            return None

    def detect_capability(self) -> HardwareCapability:
        mem_raw = self._sysctl("hw.memsize")
        total_phys = int(mem_raw) if mem_raw and mem_raw.isdigit() else None
        cpu_model = self._sysctl("machdep.cpu.brand_string") or platform.processor() or None
        arch = platform.machine() or None
        is_unified = arch is not None and arch.lower() in {"arm64", "aarch64"}
        gpus: list[GpuInfo] = []
        if is_unified:
            gpus.append(
                GpuInfo(
                    name=cpu_model or "Apple Silicon GPU",
                    vendor="Apple",
                    gpu_type="unified",
                    dedicated_vram_bytes=None,
                    shared_system_memory_bytes=total_phys,
                    vram_provenance="unavailable",
                )
            )
        primary_gpu = _select_primary_gpu(gpus)
        cap_dict = {
            "os_name": platform.system() or None,
            "os_version": platform.mac_ver()[0] or platform.version() or None,
            "architecture": arch,
            "cpu_model": cpu_model,
            "logical_processors": os.cpu_count(),
            "total_physical_ram_bytes": total_phys,
            "commit_limit_bytes": None,
            "primary_gpu": primary_gpu,
        }
        return HardwareCapability(
            os_name=cap_dict["os_name"],
            os_version=cap_dict["os_version"],
            os_release=platform.release() or None,
            architecture=arch,
            cpu_model=cpu_model,
            logical_processors=cap_dict["logical_processors"],
            total_physical_ram_bytes=total_phys,
            commit_limit_bytes=None,
            gpus=gpus,
            primary_gpu=primary_gpu,
            has_discrete_gpu=False if is_unified else None,
            is_unified_memory=is_unified,
            detection_platform="darwin",
            warnings=["Dynamic macOS memory availability requires vm_stat parsing (not yet enabled)."],
            unavailable_fields=_collect_unavailable_capability_fields(cap_dict),
        )

    def detect_availability(self) -> ResourceAvailability:
        return ResourceAvailability(
            available_physical_ram_bytes=None,
            used_physical_ram_bytes=None,
            memory_load_pct=None,
            commit_limit_bytes=None,
            available_commit_bytes=None,
            used_commit_bytes=None,
            available_vram_bytes=None,
            warnings=["Dynamic memory availability probe is not yet implemented on macOS."],
            unavailable_fields=[
                "available_physical_ram_bytes",
                "commit_limit_bytes",
                "available_commit_bytes",
                "available_vram_bytes",
            ],
        )


def create_default_provider() -> HardwareProvider:
    if sys.platform == "win32":
        return WindowsHardwareProvider()
    if sys.platform == "darwin":
        return MacOSHardwareProvider()
    return LinuxHardwareProvider()


class HardwareService:
    """Caches static HardwareCapability and fetches fresh ResourceAvailability on demand."""

    def __init__(
        self,
        provider: HardwareProvider | None = None,
        static_ttl_seconds: float = 3600.0,
    ) -> None:
        self._provider = provider or create_default_provider()
        self._static_ttl_seconds = static_ttl_seconds
        self._lock = threading.Lock()
        self._cached_capability: HardwareCapability | None = None
        self._cached_at: float = 0.0

    def get_capability(self, *, refresh: bool = False) -> tuple[HardwareCapability, bool]:
        with self._lock:
            now = time.monotonic()
            if (
                not refresh
                and self._cached_capability is not None
                and (now - self._cached_at) < self._static_ttl_seconds
            ):
                return self._cached_capability, True
            capability = self._provider.detect_capability()
            self._cached_capability = capability
            self._cached_at = now
            return capability, False

    def get_availability(self) -> ResourceAvailability:
        return self._provider.detect_availability()

    def get_report(self, *, refresh_static: bool = False) -> HardwareReport:
        capability, was_cached = self.get_capability(refresh=refresh_static)
        availability = self.get_availability()
        return HardwareReport(
            hardware_capability=capability,
            resource_availability=availability,
            static_cached=was_cached,
        )


hardware_service = HardwareService()
