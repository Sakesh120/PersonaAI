const API_BASE_URL = (import.meta.env.VITE_API_URL || "http://127.0.0.1:3001").replace(/\/$/, "")

export type Provenance =
  | "measured"
  | "architecture_calculated"
  | "heuristic_estimate"
  | "policy_configured"
  | "unavailable"

export type MultitaskingProfile = "light" | "balanced" | "heavy"

export type HardwareFitStatus =
  | "comfortable"
  | "tight"
  | "marginal"
  | "exceeds_profile"
  | "incompatible"

export type RuntimeFitStatus =
  | "ready"
  | "constrained"
  | "insufficient_now"
  | "runtime_unavailable"

export type PerformanceClass =
  | "lightweight_responsive"
  | "balanced"
  | "heavy_slower"

export interface GpuInfo {
  name: string
  vendor: string | null
  gpu_type: "discrete" | "integrated" | "software" | "unified" | "unknown"
  dedicated_vram_bytes: number | null
  shared_system_memory_bytes: number | null
  is_software_adapter: boolean
  vram_provenance: string
}

export interface HardwareCapability {
  os_name: string | null
  os_version: string | null
  os_release: string | null
  architecture: string | null
  cpu_model: string | null
  logical_processors: number | null
  total_physical_ram_bytes: number | null
  commit_limit_bytes: number | null
  gpus: GpuInfo[]
  primary_gpu: GpuInfo | null
  has_discrete_gpu: boolean | null
  is_unified_memory: boolean
  detection_platform: string
  detected_at: string
  provenance: Provenance
  warnings: string[]
  unavailable_fields: string[]
}

export interface ResourceAvailability {
  available_physical_ram_bytes: number | null
  used_physical_ram_bytes: number | null
  memory_load_pct: number | null
  commit_limit_bytes: number | null
  available_commit_bytes: number | null
  used_commit_bytes: number | null
  available_vram_bytes: number | null
  vram_availability_source: string | null
  measured_at: string
  provenance: Provenance
  warnings: string[]
  unavailable_fields: string[]
}

export interface ReservePolicyInfo {
  id: MultitaskingProfile
  label: string
  description: string
  effective_ram_reserve_bytes: number
  vram_reserve_bytes: number
  rationale: string
  provenance: Provenance
}

export interface MemoryBreakdown {
  download_size_bytes: number
  download_size_provenance: Provenance
  weights_bytes: number
  weights_provenance: Provenance
  recurrent_state_bytes: number
  runtime_overhead_bytes: number
  runtime_overhead_provenance: Provenance
  runtime_memory_bytes: number
  kv_cache_bytes: number
  kv_cache_provenance: Provenance
  kv_cache_uncertainty_pct: number
  kv_cache_note: string
  multitasking_reserve_bytes: number
  multitasking_reserve_provenance: Provenance
  os_reserve_bytes: number
  os_reserve_provenance: Provenance
  total_model_bytes: number
  total_with_reserve_bytes: number
  estimated_vram_bytes: number
  estimated_system_ram_bytes: number
  placement: "gpu_full" | "gpu_partial" | "unified_memory" | "cpu_only"
  loaded_size_bytes: number | null
  loaded_vram_bytes: number | null
}

export interface ContextEvaluation {
  num_ctx: number
  label: string
  fit_status: HardwareFitStatus
  fits_profile: boolean
  memory: MemoryBreakdown
  headroom_bytes: number | null
  warnings: string[]
  note: string
}

export interface HardwareModelEvaluation {
  name: string
  display_name: string
  source: "installed" | "catalog"
  is_installed: boolean
  family: string | null
  architecture: string | null
  parameters_b: number | null
  quantization: string | null
  quantization_bits: number | null
  ollama_compatible: boolean
  download_size_bytes: number
  download_size_provenance: Provenance
  file_size_bytes: number | null
  file_size_provenance: Provenance
  context_length_max: number | null
  capabilities: string[]
  is_multimodal: boolean
  quality_tier: number | null
  summary: string
  tradeoffs: string
  metadata_provenance: Provenance
  hardware_fit: HardwareFitStatus
  meets_profile: boolean
  recommended_num_ctx: number | null
  suggested_context_range: {
    min_ctx: number | null
    recommended_ctx: number | null
    max_comfortable_ctx: number | null
  }
  memory: MemoryBreakdown
  context_profiles: ContextEvaluation[]
  performance_class: PerformanceClass
  performance_label: string
  confidence: "high" | "medium" | "low"
  reasons: string[]
  warnings: string[]
  score: number
}

export interface HardwareRecommendation {
  calculated_at: string
  multitasking_profile: MultitaskingProfile
  reserve_policy: ReservePolicyInfo
  available_multitasking_profiles: ReservePolicyInfo[]
  usable_ram_budget_bytes: number | null
  has_safe_fit: boolean
  recommended: HardwareModelEvaluation | null
  alternatives: HardwareModelEvaluation[]
  closest_compromises: HardwareModelEvaluation[]
  why_selected: string[]
  why_larger_not_recommended: string[]
  available_context_profiles: number[]
  models: HardwareModelEvaluation[]
  warnings: string[]
}

export interface LoadedModelInfo {
  name?: string
  model?: string
  size?: number
  size_vram?: number
  context_length?: number
}

export interface RuntimeFitReport {
  measured_at: string
  model: string | null
  num_ctx: number
  status: RuntimeFitStatus
  status_label: string
  is_installed: boolean
  ollama_available: boolean
  reasons: string[]
  suggestions: string[]
  estimated_total_bytes: number | null
  delta_ram_needed_bytes: number | null
  ram_headroom_bytes: number | null
  commit_headroom_bytes: number | null
  memory: MemoryBreakdown | null
  loaded_models: LoadedModelInfo[]
  resource_availability: ResourceAvailability
}

export interface ManagerReportResponse {
  calculated_at: string
  ollama_available: boolean
  hardware_capability: HardwareCapability
  hardware_recommendation: HardwareRecommendation
  runtime_fit: RuntimeFitReport
  current_configuration: {
    model: string | null
    num_ctx: number
    context_profile?: string
    multitasking_profile: MultitaskingProfile
    is_installed: boolean
    runtime_status: RuntimeFitStatus
  }
}

export interface UpdateConfigResponse {
  persisted: {
    model: string
    numCtx: number
    contextProfile: string
    multitaskingProfile: MultitaskingProfile
    updatedAt: string | null
    source: string
  }
  synced: boolean
  warning?: string
  config?: {
    model: string
    num_ctx: number
    context_profile: string
    multitasking_profile: MultitaskingProfile
    active_generations: number
    applied_immediately: boolean
    pending_active_generations: number
    last_warning: string | null
  }
  runtime_fit?: RuntimeFitReport
}

export interface PullProgressEvent {
  status?: string
  digest?: string
  total?: number
  completed?: number
  error?: string
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, init)
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as { error?: string; details?: string } | null
    throw new Error(body?.details || body?.error || `Request failed (${response.status})`)
  }
  return response.json() as Promise<T>
}

export function fetchModelRecommendations(options?: {
  refreshHardware?: boolean
  includeCatalog?: boolean
  multitaskingProfile?: MultitaskingProfile
}): Promise<ManagerReportResponse> {
  const params = new URLSearchParams()
  if (options?.refreshHardware) params.set("refresh_hardware", "true")
  if (options?.includeCatalog === false) params.set("include_catalog", "false")
  if (options?.multitaskingProfile) params.set("multitasking_profile", options.multitaskingProfile)
  const suffix = params.toString() ? `?${params.toString()}` : ""
  return requestJson<ManagerReportResponse>(`/api/models/recommendations${suffix}`)
}

export function fetchRuntimeFit(options?: {
  model?: string
  numCtx?: number
}): Promise<RuntimeFitReport> {
  const params = new URLSearchParams()
  if (options?.model) params.set("model", options.model)
  if (options?.numCtx !== undefined) params.set("num_ctx", String(options.numCtx))
  const suffix = params.toString() ? `?${params.toString()}` : ""
  return requestJson<RuntimeFitReport>(`/api/models/runtime-fit${suffix}`)
}

export function saveModelConfig(payload: {
  model?: string
  num_ctx?: number
  context_profile?: string
  multitasking_profile?: MultitaskingProfile
}): Promise<UpdateConfigResponse> {
  return requestJson<UpdateConfigResponse>("/api/models/config", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  })
}

export async function pullModel(
  model: string,
  onProgress: (event: PullProgressEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const response = await fetch(`${API_BASE_URL}/api/models/pull`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model }),
    signal,
  })

  if (!response.ok) {
    const text = await response.text().catch(() => "")
    throw new Error(text || `Download failed (${response.status})`)
  }
  if (!response.body) {
    throw new Error("Server returned no download progress stream.")
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ""

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split("\n")
      buffer = lines.pop() ?? ""
      for (const rawLine of lines) {
        const line = rawLine.trim()
        if (!line) continue
        const event = JSON.parse(line) as PullProgressEvent
        onProgress(event)
        if (event.error) {
          throw new Error(event.error)
        }
      }
    }
    const trailing = buffer.trim()
    if (trailing) {
      const event = JSON.parse(trailing) as PullProgressEvent
      onProgress(event)
      if (event.error) {
        throw new Error(event.error)
      }
    }
  } finally {
    reader.releaseLock()
  }
}
