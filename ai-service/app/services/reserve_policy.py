from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

MiB = 1024 * 1024
GiB = 1024 * 1024 * 1024

MultitaskingProfileId = Literal["light", "balanced", "heavy"]
VALID_MULTITASKING_PROFILES: tuple[MultitaskingProfileId, ...] = ("light", "balanced", "heavy")
DEFAULT_MULTITASKING_PROFILE: MultitaskingProfileId = "balanced"


@dataclass(frozen=True)
class ReservePolicy:
    """Centralized, configurable memory reserve policy for a multitasking profile.

    All formulas apply against *static* total physical RAM (never live free RAM)
    so hardware recommendations remain stable while background apps fluctuate.

    Formula:
        raw_ram_reserve = base_ram_reserve_bytes + ram_fraction * total_physical_ram_bytes
        ram_reserve     = clamp(raw_ram_reserve, min_ram_reserve_bytes, max_ram_reserve_bytes)
        ram_reserve     = min(ram_reserve, max_ram_reserve_ratio * total_physical_ram_bytes)
    """

    id: MultitaskingProfileId
    label: str
    description: str
    base_ram_reserve_bytes: int
    ram_fraction: float
    min_ram_reserve_bytes: int
    max_ram_reserve_bytes: int
    max_ram_reserve_ratio: float
    vram_reserve_bytes: int
    rationale: str

    def compute_ram_reserve_bytes(self, total_physical_ram_bytes: int | None) -> int:
        if total_physical_ram_bytes is None or total_physical_ram_bytes <= 0:
            return self.min_ram_reserve_bytes
        raw = int(self.base_ram_reserve_bytes + self.ram_fraction * total_physical_ram_bytes)
        clamped = max(self.min_ram_reserve_bytes, min(self.max_ram_reserve_bytes, raw))
        capped_by_total = int(self.max_ram_reserve_ratio * total_physical_ram_bytes)
        return max(0, min(clamped, capped_by_total))

    def to_dict(self, total_physical_ram_bytes: int | None = None) -> dict[str, Any]:
        data = asdict(self)
        data["effective_ram_reserve_bytes"] = self.compute_ram_reserve_bytes(total_physical_ram_bytes)
        data["provenance"] = "policy_configured"
        return data


DEFAULT_RESERVE_POLICIES: dict[MultitaskingProfileId, ReservePolicy] = {
    "light": ReservePolicy(
        id="light",
        label="Light Multitasking",
        description="Dedicated assistant sessions with OS and minimal background apps.",
        base_ram_reserve_bytes=int(3.0 * GiB),
        ram_fraction=0.10,
        min_ram_reserve_bytes=int(3.0 * GiB),
        max_ram_reserve_bytes=int(8.0 * GiB),
        max_ram_reserve_ratio=0.70,
        vram_reserve_bytes=int(512 * MiB),
        rationale=(
            "Reserves baseline OS memory plus a small foreground buffer (~3.8 GiB on 8 GB, "
            "~4.6 GiB on 16 GB, ~6.2 GiB on 32 GB) and 512 MiB VRAM for desktop compositing."
        ),
    ),
    "balanced": ReservePolicy(
        id="balanced",
        label="Balanced Multitasking",
        description="Everyday use with OS, browser tabs, editor/IDE, and office apps open.",
        base_ram_reserve_bytes=int(4.5 * GiB),
        ram_fraction=0.15,
        min_ram_reserve_bytes=int(4.5 * GiB),
        max_ram_reserve_bytes=int(12.0 * GiB),
        max_ram_reserve_ratio=0.75,
        vram_reserve_bytes=int(768 * MiB),
        rationale=(
            "Default policy reflecting everyday desktop multitasking (~5.7 GiB on 8 GB, "
            "~6.9 GiB on 16 GB, ~9.3 GiB on 32 GB) and 768 MiB VRAM for display/hardware-accelerated apps."
        ),
    ),
    "heavy": ReservePolicy(
        id="heavy",
        label="Heavy Multitasking",
        description="Running heavy browser workloads, IDE builds, Docker/VMs, or creative apps alongside PersonaAI.",
        base_ram_reserve_bytes=int(6.0 * GiB),
        ram_fraction=0.25,
        min_ram_reserve_bytes=int(5.5 * GiB),
        max_ram_reserve_bytes=int(20.0 * GiB),
        max_ram_reserve_ratio=0.78,
        vram_reserve_bytes=int(1024 * MiB),
        rationale=(
            "Protects responsiveness under heavy concurrent workloads (~6.2 GiB on 8 GB, "
            "~9.9 GiB on 16 GB, ~14.0 GiB on 32 GB) and reserves 1 GiB VRAM for GPU-heavy apps."
        ),
    ),
}


def normalize_multitasking_profile(value: str | None) -> MultitaskingProfileId:
    if not value:
        return DEFAULT_MULTITASKING_PROFILE
    cleaned = value.strip().lower()
    if cleaned in VALID_MULTITASKING_PROFILES:
        return cleaned  # type: ignore[return-value]
    raise ValueError(
        f"Invalid multitasking_profile '{value}'. Expected one of: {', '.join(VALID_MULTITASKING_PROFILES)}."
    )


def get_reserve_policy(
    profile: str | None = None,
    policies: dict[MultitaskingProfileId, ReservePolicy] | None = None,
) -> ReservePolicy:
    profile_id = normalize_multitasking_profile(profile)
    registry = policies or DEFAULT_RESERVE_POLICIES
    return registry[profile_id]


def list_reserve_policies(
    total_physical_ram_bytes: int | None = None,
    policies: dict[MultitaskingProfileId, ReservePolicy] | None = None,
) -> list[dict[str, Any]]:
    registry = policies or DEFAULT_RESERVE_POLICIES
    return [
        registry[profile_id].to_dict(total_physical_ram_bytes)
        for profile_id in VALID_MULTITASKING_PROFILES
    ]
