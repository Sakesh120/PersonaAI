from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import requests
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.services.hardware_service import hardware_service
from app.services.model_catalog import default_catalog
from app.services.ollama_client import (
    get_loaded_models,
    get_model_details,
    list_installed_models,
    stream_pull_model,
)
from app.services.recommendation_engine import (
    DEFAULT_CONTEXT_PROFILES,
    build_candidate_models,
    build_manager_report,
    evaluate_runtime_fit,
)
from app.services.reserve_policy import (
    get_reserve_policy,
    normalize_multitasking_profile,
)
from app.services.runtime_config import runtime_config

logger = logging.getLogger("personaai.models")
router = APIRouter()


class CheckFitRequest(BaseModel):
    model: str = Field(..., min_length=1)
    num_ctx: int = Field(default=4096, ge=512, le=262144)


class UpdateConfigRequest(BaseModel):
    model: str | None = Field(default=None, min_length=1)
    num_ctx: int | None = Field(default=None, ge=512, le=262144)
    context_profile: str | None = None
    multitasking_profile: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    source: str = Field(default="user")


class PullModelRequest(BaseModel):
    model: str = Field(..., min_length=1)


def _gather_ollama_state() -> tuple[bool, list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]], str | None]:
    """Best-effort Ollama metadata probe; degrades gracefully when Ollama is offline."""
    installed: list[dict[str, Any]] = []
    show_map: dict[str, dict[str, Any]] = {}
    loaded: list[dict[str, Any]] = []
    try:
        installed = list_installed_models()
    except requests.RequestException as error:
        return False, installed, show_map, loaded, str(error)

    try:
        loaded = get_loaded_models()
    except requests.RequestException as error:
        logger.debug("Could not query Ollama /api/ps: %s", error)

    for entry in installed:
        name = str(entry.get("name") or entry.get("model") or "").strip()
        if not name:
            continue
        cache_version = str(entry.get("digest") or entry.get("modified_at") or "")
        try:
            show_map[name] = get_model_details(name, cache_version=cache_version)
        except requests.RequestException as error:
            logger.debug("Could not query Ollama /api/show for %s: %s", name, error)

    return True, installed, show_map, loaded, None


@router.get("/api/hardware")
def get_hardware(refresh: bool = Query(default=False)) -> dict[str, Any]:
    """Return separated static hardware capability and live dynamic resource availability."""
    report = hardware_service.get_report(refresh_static=refresh)
    return report.to_dict()


@router.get("/api/models/installed")
def get_installed_models() -> dict[str, Any]:
    ollama_available, installed, show_map, loaded, error = _gather_ollama_state()
    candidates = build_candidate_models(
        installed,
        show_details_by_name=show_map,
        loaded_models=loaded,
        catalog=default_catalog,
        include_catalog=False,
    )
    items = [
        {
            "name": c.name,
            "display_name": c.display_name,
            "family": c.family,
            "architecture": c.architecture,
            "parameters_b": c.parameters_b,
            "quantization": c.quantization,
            "quantization_bits": c.quantization_bits,
            "file_size_bytes": c.file_size_bytes,
            "download_size_bytes": c.file_size_bytes,
            "file_size_provenance": c.file_size_provenance,
            "context_length_max": c.context_length_max,
            "capabilities": list(c.capabilities),
            "is_loaded": c.is_loaded,
            "loaded_size_bytes": c.loaded_size_bytes,
            "loaded_vram_bytes": c.loaded_vram_bytes,
            "loaded_context_length": c.loaded_context_length,
            "metadata_provenance": c.metadata_provenance,
        }
        for c in candidates
    ]
    return {
        "ollama_available": ollama_available,
        "error": error,
        "models": items,
        "active_config": runtime_config.get_config(),
    }


@router.get("/api/models/catalog")
def get_model_catalog() -> dict[str, Any]:
    return {
        "families": default_catalog.families(),
        "models": [m.to_dict() for m in default_catalog.list_models()],
    }


@router.get("/api/models/recommendations")
def get_recommendations(
    refresh_hardware: bool = Query(default=False),
    include_catalog: bool = Query(default=True),
    multitasking_profile: str | None = Query(default=None),
) -> dict[str, Any]:
    cfg = runtime_config.get_config()
    try:
        profile_id = normalize_multitasking_profile(
            multitasking_profile or cfg.get("multitasking_profile")
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))

    hw_report = hardware_service.get_report(refresh_static=refresh_hardware)
    ollama_available, installed, show_map, loaded, _error = _gather_ollama_state()
    candidates = build_candidate_models(
        installed,
        show_details_by_name=show_map,
        loaded_models=loaded,
        catalog=default_catalog,
        include_catalog=include_catalog,
    )
    return build_manager_report(
        hw_report.hardware_capability,
        hw_report.resource_availability,
        candidates,
        multitasking_profile=profile_id,
        current_model=cfg["model"],
        current_num_ctx=cfg["num_ctx"],
        ollama_available=ollama_available,
        loaded_models=loaded,
        context_profiles=DEFAULT_CONTEXT_PROFILES,
    )


@router.get("/api/models/runtime-fit")
def get_runtime_fit(
    model: str | None = Query(default=None),
    num_ctx: int | None = Query(default=None, ge=512, le=262144),
) -> dict[str, Any]:
    """Independent live runtime fit monitor (never mutates hardware recommendations)."""
    cfg = runtime_config.get_config()
    target_model = (model or cfg["model"]).strip()
    target_ctx = num_ctx if num_ctx is not None else cfg["num_ctx"]
    policy = get_reserve_policy(cfg.get("multitasking_profile"))

    hw_report = hardware_service.get_report(refresh_static=False)
    ollama_available, installed, show_map, loaded, _error = _gather_ollama_state()
    candidates = build_candidate_models(
        installed,
        show_details_by_name=show_map,
        loaded_models=loaded,
        catalog=default_catalog,
        include_catalog=True,
    )
    candidate = next((c for c in candidates if c.name.lower() == target_model.lower()), None)
    return evaluate_runtime_fit(
        candidate,
        target_model,
        target_ctx,
        hw_report.hardware_capability,
        hw_report.resource_availability,
        ollama_available=ollama_available,
        loaded_models=loaded,
        policy=policy,
    )


@router.post("/api/models/check-fit")
def check_model_fit(request: CheckFitRequest) -> dict[str, Any]:
    """Perform a fresh dynamic RAM/commit check before loading a model & context profile."""
    return get_runtime_fit(model=request.model, num_ctx=request.num_ctx)


@router.get("/api/models/config")
def get_runtime_config() -> dict[str, Any]:
    return runtime_config.get_config()


@router.put("/api/models/config")
def update_runtime_config(request: UpdateConfigRequest) -> dict[str, Any]:
    """Update the authoritative runtime config safely without interrupting active generations."""
    current = runtime_config.get_config()
    target_model = request.model or current["model"]
    target_ctx = request.num_ctx if request.num_ctx is not None else current["num_ctx"]

    try:
        profile_id = normalize_multitasking_profile(
            request.multitasking_profile or current.get("multitasking_profile")
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))

    fit_result = get_runtime_fit(model=target_model, num_ctx=target_ctx)
    warning_summary = (
        " ".join(fit_result["reasons"])
        if fit_result["status"] in {"constrained", "insufficient_now", "runtime_unavailable"}
        else None
    )

    try:
        updated = runtime_config.update(
            model=target_model,
            num_ctx=target_ctx,
            context_profile=request.context_profile,
            multitasking_profile=profile_id,
            temperature=request.temperature,
            source=request.source,
            warning=warning_summary,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))

    return {
        "config": updated,
        "runtime_fit": fit_result,
    }


@router.post("/api/models/pull")
async def pull_model(request: PullModelRequest) -> StreamingResponse:
    """Pull a model from Ollama. UI must require explicit user confirmation before calling."""
    model_name = request.model.strip()
    if not model_name:
        raise HTTPException(status_code=400, detail="model name is required")

    async def event_stream():
        try:
            async for line in stream_pull_model(model_name):
                yield line
        except (httpx.HTTPError, OSError) as error:
            yield json.dumps({"error": f"Failed to pull '{model_name}': {error}"}) + "\n"

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )
