# Hardware-Aware Model Recommendations

PersonaAI separates local model selection into **two independent systems**:

1. **Hardware-Based Model Recommendation Engine** (`recommend_for_hardware`) — determines the best local model for your computer's static hardware and chosen multitasking profile.
2. **Live Runtime Fit Monitor** (`evaluate_runtime_fit`) — checks whether your currently selected model and context window can run comfortably *right now*.

Changing live memory availability (for example, opening browsers, VS Code, or Docker) **never changes the primary hardware recommendation**.

## Centralized Multitasking Reserve Policy

Defined in `ai-service/app/services/reserve_policy.py` and applied strictly against **static total physical RAM**:

```
raw_ram_reserve = base_ram_reserve_bytes + ram_fraction × total_physical_ram_bytes
ram_reserve     = clamp(raw_ram_reserve, min_ram_reserve_bytes, max_ram_reserve_bytes)
ram_reserve     = min(ram_reserve, max_ram_reserve_ratio × total_physical_ram_bytes)
```

| Profile | Base + Fraction | Min / Max (Cap) | Example Reserve (8 / 16 / 32 GB) | Discrete VRAM Reserve |
| --- | --- | --- | --- | --- |
| `light` | `3.0 GiB + 10%` | `3.0–8.0 GiB` (70%) | `3.8 / 4.6 / 6.2 GiB` | `512 MiB` |
| `balanced` *(default)* | `4.5 GiB + 15%` | `4.5–12.0 GiB` (75%) | `5.7 / 6.9 / 9.3 GiB` | `768 MiB` |
| `heavy` | `6.0 GiB + 25%` | `5.5–20.0 GiB` (78%) | `6.2 / 9.9 / 14.0 GiB` | `1024 MiB` |

- Shared integrated GPU memory (e.g., Intel Iris Xe) is **never** counted as dedicated VRAM or additional physical RAM.
- Discrete GPU VRAM reserve keeps display compositing and GPU-accelerated apps responsive.
- Policy parameters are centralized and configurable for tuning against real-device validation.

## Separated Memory Concepts

Every model evaluation distinguishes:

1. **Download size (`download_size_bytes`)** — persistent disk storage required by Ollama (`measured` from `/api/tags` when installed; catalog estimate otherwise).
2. **Runtime memory (`runtime_memory_bytes`)** — weights + runtime overhead (`550 MiB + 5% × weights`, `+450 MiB` if multimodal) + hybrid recurrent state buffer if applicable.
3. **Context memory (`kv_cache_bytes`)** — KV cache memory scaling with `num_ctx`:
   - Dense attention with `/api/show` geometry: `2 × layers × kv_heads × head_dim × num_ctx × 2` (`architecture_calculated`, `±12%`).
   - Hybrid linear/full-attention (e.g., `qwen35`): scales full-attention layers by `full_attention_interval` when exposed (`±25%`), otherwise conservative heuristic (`±40%`).
   - Missing geometry fallback: parameter-scaled heuristic (`±35%`).

## Qualitative Performance & Honesty

- When no real inference benchmark measurement exists, PersonaAI reports only qualitative classes: `Lightweight / responsive`, `Balanced`, or `Heavy / slower`. It **never invents tokens-per-second numbers**.
- If no candidate safely meets the chosen multitasking profile, PersonaAI reports `has_safe_fit: false` (`recommended: null`) and lists `closest_compromises` rather than falsely recommending an unsuitable model.

## Live Runtime Fit Monitor Statuses

Evaluated independently from `GET /api/models/runtime-fit`:

| Status | Meaning |
| --- | --- |
| `ready` (`Ready`) | Sufficient free RAM and Windows/system commit (≥ 1.5 GiB headroom) and Ollama reachable. |
| `constrained` (`Constrained`) | Can load right now, but headroom is tight (< 1.5 GiB) or live VRAM will spill to system RAM. |
| `insufficient_now` (`Insufficient Now`) | Exceeds current free physical RAM or available system commit. |
| `runtime_unavailable` (`Runtime Unavailable`) | Ollama is unreachable or the selected model is not installed/recognized. |

## Persistence & Safe Switching

- SQLite `app_settings` persists `selected_model`, `selected_num_ctx`, `selected_context_profile`, and `selected_multitasking_profile`.
- Changing recommendations or live memory pressure never silently overwrites the user's selected model.
- Model/context updates apply atomically at the next request boundary via `RuntimeConfigManager.acquire_generation()`, without interrupting active streaming responses.
