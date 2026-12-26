import { useCallback, useEffect, useRef, useState } from "react"
import {
  fetchModelRecommendations,
  fetchRuntimeFit,
  pullModel,
  saveModelConfig,
  type HardwareFitStatus,
  type HardwareModelEvaluation,
  type ManagerReportResponse,
  type MemoryBreakdown,
  type MultitaskingProfile,
  type Provenance,
  type PullProgressEvent,
  type RuntimeFitReport,
  type RuntimeFitStatus,
} from "../services/modelsApi"

const GiB = 1024 * 1024 * 1024
const MiB = 1024 * 1024

function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "Unavailable"
  if (bytes >= GiB) return `${(bytes / GiB).toFixed(2)} GiB`
  if (bytes >= MiB) return `${Math.round(bytes / MiB)} MiB`
  return `${bytes} B`
}

function formatCtx(ctx: number | null | undefined): string {
  if (!ctx) return "—"
  return ctx >= 1024 && ctx % 1024 === 0 ? `${ctx / 1024}K` : String(ctx)
}

function contextProfileName(numCtx: number): string {
  if (numCtx <= 2048) return "compact"
  if (numCtx <= 4096) return "balanced"
  if (numCtx <= 8192) return "extended"
  return "large"
}

function hardwareFitBadge(status: HardwareFitStatus): { label: string; className: string } {
  switch (status) {
    case "comfortable":
      return {
        label: "Comfortable Fit",
        className: "border-emerald-500/30 bg-emerald-500/10 text-emerald-300",
      }
    case "tight":
      return {
        label: "Tight Fit",
        className: "border-amber-500/30 bg-amber-500/10 text-amber-300",
      }
    case "marginal":
      return {
        label: "Marginal",
        className: "border-orange-500/30 bg-orange-500/10 text-orange-300",
      }
    case "exceeds_profile":
      return {
        label: "Exceeds Profile",
        className: "border-rose-500/30 bg-rose-500/10 text-rose-300",
      }
    default:
      return {
        label: "Incompatible",
        className: "border-rose-600/40 bg-rose-900/30 text-rose-300",
      }
  }
}

function runtimeStatusBadge(status: RuntimeFitStatus): { label: string; className: string } {
  switch (status) {
    case "ready":
      return {
        label: "Ready",
        className: "border-emerald-500/30 bg-emerald-500/10 text-emerald-300",
      }
    case "constrained":
      return {
        label: "Constrained",
        className: "border-amber-500/30 bg-amber-500/10 text-amber-300",
      }
    case "insufficient_now":
      return {
        label: "Insufficient Now",
        className: "border-rose-500/30 bg-rose-500/10 text-rose-300",
      }
    default:
      return {
        label: "Runtime Unavailable",
        className: "border-gray-500/30 bg-gray-500/10 text-gray-300",
      }
  }
}

function provenanceBadge(provenance: Provenance): { label: string; className: string } {
  switch (provenance) {
    case "measured":
      return {
        label: "Measured",
        className: "bg-sky-500/10 text-sky-300 border-sky-500/20",
      }
    case "architecture_calculated":
      return {
        label: "Calculated",
        className: "bg-indigo-500/10 text-indigo-300 border-indigo-500/20",
      }
    case "policy_configured":
      return {
        label: "Policy",
        className: "bg-purple-500/10 text-purple-300 border-purple-500/20",
      }
    case "heuristic_estimate":
      return {
        label: "Estimate",
        className: "bg-amber-500/10 text-amber-300 border-amber-500/20",
      }
    default:
      return {
        label: "Unavailable",
        className: "bg-gray-500/10 text-gray-400 border-gray-500/20",
      }
  }
}

function placementLabel(placement: MemoryBreakdown["placement"]): string {
  switch (placement) {
    case "gpu_full":
      return "GPU VRAM"
    case "gpu_partial":
      return "GPU + RAM"
    case "unified_memory":
      return "Unified Memory"
    default:
      return "CPU + RAM"
  }
}

function ProvenancePill({ provenance }: { provenance: Provenance }) {
  const badge = provenanceBadge(provenance)
  return (
    <span className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-medium ${badge.className}`}>
      {badge.label}
    </span>
  )
}

function SeparatedMemoryCard({ memory }: { memory: MemoryBreakdown }) {
  return (
    <div className="space-y-1.5 rounded-lg border border-[#263449] bg-[#0B1020]/70 p-3 text-xs">
      <div className="flex items-center justify-between gap-2">
        <span className="text-gray-400">Download size (disk storage)</span>
        <span className="flex items-center gap-1.5 text-gray-200">
          {formatBytes(memory.download_size_bytes)}
          <ProvenancePill provenance={memory.download_size_provenance} />
        </span>
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="text-gray-400">Runtime memory (weights + overhead)</span>
        <span className="flex items-center gap-1.5 text-gray-200">
          {formatBytes(memory.runtime_memory_bytes)}
          <ProvenancePill provenance={memory.weights_provenance} />
        </span>
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="text-gray-400">Context memory (KV ±{memory.kv_cache_uncertainty_pct}%)</span>
        <span className="flex items-center gap-1.5 text-gray-200">
          {formatBytes(memory.kv_cache_bytes)}
          <ProvenancePill provenance={memory.kv_cache_provenance} />
        </span>
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="text-gray-400">Multitasking reserve</span>
        <span className="flex items-center gap-1.5 text-gray-200">
          {formatBytes(memory.multitasking_reserve_bytes)}
          <ProvenancePill provenance={memory.multitasking_reserve_provenance} />
        </span>
      </div>
      <div className="flex items-center justify-between border-t border-[#263449] pt-1.5 font-medium text-white">
        <span>Total loaded ({placementLabel(memory.placement)})</span>
        <span>{formatBytes(memory.total_model_bytes)}</span>
      </div>
      <p className="pt-0.5 text-[11px] leading-4 text-gray-500">{memory.kv_cache_note}</p>
    </div>
  )
}

function ModelManagerPanel() {
  const [data, setData] = useState<ManagerReportResponse | null>(null)
  const [liveFit, setLiveFit] = useState<RuntimeFitReport | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshingLive, setRefreshingLive] = useState(false)
  const [refreshingHardware, setRefreshingHardware] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [pendingDownload, setPendingDownload] = useState<HardwareModelEvaluation | null>(null)
  const [downloadingModel, setDownloadingModel] = useState<string | null>(null)
  const [pullProgress, setPullProgress] = useState<PullProgressEvent | null>(null)
  const [pullError, setPullError] = useState<string | null>(null)
  const pullAbortRef = useRef<AbortController | null>(null)

  const loadFullReport = useCallback(
    async (options?: { refreshHardware?: boolean; profile?: MultitaskingProfile }) => {
      if (options?.refreshHardware) {
        setRefreshingHardware(true)
      }
      setError(null)
      try {
        const response = await fetchModelRecommendations({
          refreshHardware: options?.refreshHardware,
          includeCatalog: true,
          multitaskingProfile: options?.profile,
        })
        setData(response)
        setLiveFit(response.runtime_fit)
      } catch (err) {
        setError(err instanceof Error ? err.message : "Could not load model recommendations.")
      } finally {
        setLoading(false)
        setRefreshingHardware(false)
      }
    },
    []
  )

  const refreshLiveStatus = useCallback(async () => {
    setRefreshingLive(true)
    try {
      const updated = await fetchRuntimeFit()
      setLiveFit(updated)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not refresh live availability.")
    } finally {
      setRefreshingLive(false)
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    fetchModelRecommendations({ refreshHardware: false, includeCatalog: true })
      .then((response) => {
        if (!cancelled) {
          setData(response)
          setLiveFit(response.runtime_fit)
          setError(null)
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Could not load model recommendations.")
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false)
        }
      })

    return () => {
      cancelled = true
      pullAbortRef.current?.abort()
    }
  }, [])

  const handleChangeMultitaskingProfile = async (profile: MultitaskingProfile) => {
    setSaving(true)
    setNotice(null)
    setError(null)
    try {
      await saveModelConfig({ multitasking_profile: profile })
      await loadFullReport({ profile })
      setNotice(`Multitasking profile updated to ${profile}.`)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save multitasking profile.")
    } finally {
      setSaving(false)
    }
  }

  const handleSelectModel = async (evaluation: HardwareModelEvaluation, numCtxOverride?: number) => {
    const nextCtx = numCtxOverride ?? evaluation.recommended_num_ctx ?? 4096
    setSaving(true)
    setNotice(null)
    setError(null)
    try {
      const result = await saveModelConfig({
        model: evaluation.name,
        num_ctx: nextCtx,
        context_profile: contextProfileName(nextCtx),
      })
      if (result.config && result.config.pending_active_generations > 0) {
        setNotice(
          `Saved ${evaluation.display_name} (${formatCtx(nextCtx)} ctx). Active reply will finish on the previous model; upcoming messages will use this selection.`
        )
      } else if (result.warning) {
        setNotice(result.warning)
      } else {
        setNotice(`Selected model updated to ${evaluation.display_name} (${formatCtx(nextCtx)} ctx).`)
      }
      await loadFullReport()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save model configuration.")
    } finally {
      setSaving(false)
    }
  }

  const handleSelectContext = async (modelName: string, numCtx: number) => {
    setSaving(true)
    setNotice(null)
    setError(null)
    try {
      const result = await saveModelConfig({
        model: modelName,
        num_ctx: numCtx,
        context_profile: contextProfileName(numCtx),
      })
      if (result.config && result.config.pending_active_generations > 0) {
        setNotice(
          `Context size updated to ${formatCtx(numCtx)} for upcoming messages (active generation unaffected).`
        )
      } else if (result.warning) {
        setNotice(result.warning)
      } else {
        setNotice(`Context allocation set to ${formatCtx(numCtx)} tokens.`)
      }
      await loadFullReport()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update context length.")
    } finally {
      setSaving(false)
    }
  }

  const handleConfirmDownload = async (evaluation: HardwareModelEvaluation) => {
    setPendingDownload(null)
    setDownloadingModel(evaluation.name)
    setPullProgress({ status: "Starting download…" })
    setPullError(null)
    setNotice(null)

    const controller = new AbortController()
    pullAbortRef.current = controller

    try {
      await pullModel(
        evaluation.name,
        (event) => setPullProgress(event),
        controller.signal
      )
      setNotice(`Downloaded ${evaluation.display_name}. You can now select it below.`)
      await loadFullReport()
    } catch (err) {
      if (!controller.signal.aborted) {
        setPullError(err instanceof Error ? err.message : "Model download failed.")
      }
    } finally {
      setDownloadingModel(null)
      pullAbortRef.current = null
    }
  }

  const cap = data?.hardware_capability
  const rec = data?.hardware_recommendation
  const current = data?.current_configuration
  const activeRuntimeFit = liveFit ?? data?.runtime_fit
  const currentModelEval = rec?.models.find(
    (item) => current?.model && item.name.toLowerCase() === current.model.toLowerCase()
  )
  const downloadPct =
    pullProgress?.total && pullProgress?.completed !== undefined
      ? Math.min(100, Math.round((pullProgress.completed / pullProgress.total) * 100))
      : null

  return (
    <div className="space-y-6">
      {loading && !data && (
        <div className="rounded-2xl border border-white/10 bg-[#11182B] p-6 text-sm text-gray-400">
          Detecting hardware capabilities and computing recommendations…
        </div>
      )}

      {error && (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 p-4 text-sm text-rose-200">
          {error}
        </div>
      )}

      {notice && (
        <div className="rounded-xl border border-sky-500/30 bg-sky-500/10 p-3 text-xs text-sky-200">
          {notice}
        </div>
      )}

      {pullError && (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-200">
          Download error: {pullError}
        </div>
      )}

      {downloadingModel && (
        <div className="rounded-xl border border-sky-500/30 bg-[#11182B] p-4">
          <div className="flex items-center justify-between text-xs text-sky-200">
            <span>Downloading {downloadingModel}: {pullProgress?.status || "Working…"}</span>
            <div className="flex items-center gap-3">
              {downloadPct !== null && <span>{downloadPct}%</span>}
              <button
                type="button"
                onClick={() => pullAbortRef.current?.abort()}
                className="text-rose-300 hover:underline"
              >
                Cancel
              </button>
            </div>
          </div>
          <div className="mt-2 h-2 overflow-hidden rounded-full bg-white/10">
            <div className="h-full bg-sky-400 transition-all" style={{ width: `${downloadPct ?? 12}%` }} />
          </div>
        </div>
      )}

      {pendingDownload && (
        <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-4">
          <p className="text-sm font-medium text-amber-100">
            Confirm download: {pendingDownload.display_name} ({pendingDownload.name})
          </p>
          <p className="mt-1 text-xs text-amber-200/80">
            Persistent disk storage needed: ~{formatBytes(pendingDownload.download_size_bytes)} (
            {pendingDownload.download_size_provenance === "measured" ? "measured" : "estimate"}).
            Runtime memory while loaded is ~{formatBytes(pendingDownload.memory.runtime_memory_bytes)} + context KV cache.
            PersonaAI never downloads or replaces models without your approval.
          </p>
          <div className="mt-3 flex gap-2">
            <button
              type="button"
              onClick={() => void handleConfirmDownload(pendingDownload)}
              className="rounded-lg bg-[#2563EB] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#1D4ED8]"
            >
              Confirm Download
            </button>
            <button
              type="button"
              onClick={() => setPendingDownload(null)}
              className="rounded-lg border border-white/10 bg-white/5 px-3 py-1.5 text-xs text-gray-300 hover:bg-white/10"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {data && cap && rec && current && activeRuntimeFit && (
        <>
          {/* ==========================================================
              SECTION A — RECOMMENDED FOR THIS COMPUTER (Hardware-Based)
          ========================================================== */}
          <section className="rounded-2xl border border-sky-500/20 bg-[#11182B] p-6">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div>
                <p className="text-[11px] font-medium uppercase tracking-wider text-sky-400">
                  Section A · Hardware-Based
                </p>
                <h3 className="mt-1 text-lg font-semibold text-white">
                  Recommended for This Computer
                </h3>
                <p className="mt-1 text-sm text-gray-400">
                  Based on your static hardware and multitasking profile — stable even when browsers or IDEs temporarily use RAM.
                </p>
              </div>
              <button
                type="button"
                disabled={refreshingHardware}
                onClick={() => void loadFullReport({ refreshHardware: true })}
                className="rounded-lg border border-white/10 bg-white/5 px-3 py-1.5 text-xs text-gray-200 transition hover:bg-white/10 disabled:opacity-50"
              >
                {refreshingHardware ? "Re-detecting…" : "Re-detect Hardware"}
              </button>
            </div>

            {/* Multitasking Profile Selector */}
            <div className="mt-5">
              <p className="text-xs font-medium text-gray-300">Multitasking Profile</p>
              <div className="mt-2 grid gap-2.5 md:grid-cols-3">
                {rec.available_multitasking_profiles.map((profile) => {
                  const active = rec.multitasking_profile === profile.id
                  return (
                    <button
                      key={profile.id}
                      type="button"
                      disabled={saving}
                      onClick={() => void handleChangeMultitaskingProfile(profile.id)}
                      className={`rounded-xl border p-3 text-left transition ${
                        active
                          ? "border-sky-400 bg-sky-500/15"
                          : "border-[#263449] bg-[#0F172A] hover:border-white/20 disabled:opacity-50"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-sm font-semibold text-white">{profile.label}</span>
                        <span className="text-[11px] text-sky-300">
                          ~{formatBytes(profile.effective_ram_reserve_bytes)} reserved
                        </span>
                      </div>
                      <p className="mt-1 text-[11px] leading-4 text-gray-400">{profile.description}</p>
                    </button>
                  )
                })}
              </div>
              <p className="mt-2 text-[11px] text-gray-500">{rec.reserve_policy.rationale}</p>
            </div>

            {/* Primary Recommendation (or Honest No-Safe-Fit Result) */}
            <div className="mt-6">
              {rec.has_safe_fit && rec.recommended ? (
                <div className="rounded-xl border border-sky-500/30 bg-[#0F172A] p-5">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div>
                      <p className="text-[11px] uppercase tracking-wider text-sky-400">
                        Primary Recommendation
                      </p>
                      <h4 className="mt-1 text-xl font-bold text-white">
                        {rec.recommended.display_name}
                      </h4>
                      <p className="mt-0.5 text-xs text-gray-400">
                        {rec.recommended.name}
                        {rec.recommended.parameters_b !== null ? ` · ${rec.recommended.parameters_b}B` : ""}
                        {rec.recommended.quantization ? ` · ${rec.recommended.quantization}` : ""}
                        {` · ${rec.recommended.performance_label}`}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span
                        className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${
                          hardwareFitBadge(rec.recommended.hardware_fit).className
                        }`}
                      >
                        {hardwareFitBadge(rec.recommended.hardware_fit).label}
                      </span>
                      <span className="rounded-full border border-white/10 bg-white/5 px-2.5 py-0.5 text-[11px] text-gray-300">
                        {rec.recommended.confidence} confidence
                      </span>
                    </div>
                  </div>

                  <p className="mt-3 text-sm text-gray-300">{rec.recommended.summary}</p>

                  <div className="mt-4 grid gap-4 lg:grid-cols-2">
                    <SeparatedMemoryCard memory={rec.recommended.memory} />

                    <div className="space-y-3 rounded-lg border border-[#263449] bg-[#0B1020]/70 p-3 text-xs">
                      <div className="flex justify-between gap-2">
                        <span className="text-gray-400">Suggested context range</span>
                        <span className="font-medium text-white">
                          {formatCtx(rec.recommended.suggested_context_range.min_ctx)}–
                          {formatCtx(rec.recommended.suggested_context_range.max_comfortable_ctx)}
                          {" "}(default {formatCtx(rec.recommended.recommended_num_ctx)})
                        </span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="text-gray-400">Performance class (qualitative)</span>
                        <span className="text-gray-200">{rec.recommended.performance_label}</span>
                      </div>

                      {rec.why_selected.length > 0 && (
                        <div className="border-t border-[#263449] pt-2">
                          <p className="font-medium text-gray-200">Why this model</p>
                          <ul className="mt-1 space-y-1 text-gray-400">
                            {rec.why_selected.map((reason) => (
                              <li key={reason} className="flex gap-1.5">
                                <span className="text-sky-400">•</span>
                                <span>{reason}</span>
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}

                      {rec.why_larger_not_recommended.length > 0 && (
                        <div className="border-t border-[#263449] pt-2">
                          <p className="font-medium text-gray-200">Why larger models aren&apos;t recommended</p>
                          <ul className="mt-1 space-y-1 text-gray-400">
                            {rec.why_larger_not_recommended.map((reason) => (
                              <li key={reason} className="flex gap-1.5">
                                <span className="text-amber-400">•</span>
                                <span>{reason}</span>
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
                    <p className="text-xs text-gray-500">
                      Trade-off: {rec.recommended.tradeoffs}
                    </p>
                    <div className="flex gap-2">
                      {rec.recommended.is_installed ? (
                        <button
                          type="button"
                          disabled={
                            saving ||
                            current.model?.toLowerCase() === rec.recommended.name.toLowerCase()
                          }
                          onClick={() => void handleSelectModel(rec.recommended!)}
                          className={`rounded-lg px-4 py-2 text-xs font-medium transition ${
                            current.model?.toLowerCase() === rec.recommended.name.toLowerCase()
                              ? "border border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                              : "bg-[#2563EB] text-white hover:bg-[#1D4ED8] disabled:opacity-50"
                          }`}
                        >
                          {current.model?.toLowerCase() === rec.recommended.name.toLowerCase()
                            ? "Selected"
                            : "Use Recommended Model"}
                        </button>
                      ) : (
                        <button
                          type="button"
                          disabled={!data.ollama_available || Boolean(downloadingModel)}
                          onClick={() => setPendingDownload(rec.recommended!)}
                          className="rounded-lg bg-[#2563EB] px-4 py-2 text-xs font-medium text-white transition hover:bg-[#1D4ED8] disabled:opacity-50"
                        >
                          {data.ollama_available
                            ? `Download & Install (~${formatBytes(rec.recommended.download_size_bytes)})`
                            : "Start Ollama to Download"}
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              ) : (
                <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 p-5">
                  <h4 className="text-base font-semibold text-rose-100">
                    No model safely meets the {rec.reserve_policy.label} profile
                  </h4>
                  <p className="mt-1 text-xs text-rose-200/80">
                    Try switching to Light Multitasking or review the closest compromises below.
                  </p>
                  {rec.closest_compromises.length > 0 && (
                    <div className="mt-3 space-y-2">
                      {rec.closest_compromises.map((item) => (
                        <div
                          key={item.name}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-400/20 bg-[#0F172A]/80 px-3 py-2 text-xs"
                        >
                          <div>
                            <span className="font-medium text-white">{item.display_name}</span>
                            <span className="ml-2 text-gray-400">
                              Est. total: {formatBytes(item.memory.total_model_bytes)} · Download: {formatBytes(item.download_size_bytes)}
                            </span>
                          </div>
                          {item.is_installed ? (
                            <button
                              type="button"
                              disabled={saving}
                              onClick={() => void handleSelectModel(item)}
                              className="rounded bg-white/10 px-2.5 py-1 text-white hover:bg-white/20"
                            >
                              Use Anyway
                            </button>
                          ) : (
                            <button
                              type="button"
                              disabled={!data.ollama_available || Boolean(downloadingModel)}
                              onClick={() => setPendingDownload(item)}
                              className="rounded border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-sky-200 disabled:opacity-50"
                            >
                              Download…
                            </button>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Alternatives */}
            {rec.alternatives.length > 0 && (
              <div className="mt-6">
                <h4 className="mb-3 text-sm font-semibold text-white">Alternative Models</h4>
                <div className="space-y-2">
                  {rec.alternatives.map((item) => {
                    const badge = hardwareFitBadge(item.hardware_fit)
                    const isSelected = current.model?.toLowerCase() === item.name.toLowerCase()
                    return (
                      <div
                        key={item.name}
                        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#263449] bg-[#0F172A] px-4 py-3"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="text-sm font-medium text-white">{item.display_name}</span>
                            <span className={`rounded-full border px-2 py-0.5 text-[10px] font-medium ${badge.className}`}>
                              {badge.label}
                            </span>
                            <span className="rounded bg-white/5 px-1.5 py-0.5 text-[10px] text-gray-300">
                              {item.performance_label}
                            </span>
                            <span
                              className={`rounded px-1.5 py-0.5 text-[10px] ${
                                item.is_installed
                                  ? "bg-emerald-500/10 text-emerald-300"
                                  : "bg-sky-500/10 text-sky-300"
                              }`}
                            >
                              {item.is_installed ? "Installed" : "Catalog"}
                            </span>
                          </div>
                          <p className="mt-1 text-xs text-gray-400">
                            Download: {formatBytes(item.download_size_bytes)} · Runtime: {formatBytes(item.memory.runtime_memory_bytes)} · KV @ {formatCtx(item.recommended_num_ctx)}: {formatBytes(item.memory.kv_cache_bytes)} (±{item.memory.kv_cache_uncertainty_pct}%)
                          </p>
                          <p className="mt-0.5 text-[11px] text-gray-500">{item.tradeoffs}</p>
                        </div>
                        <div className="shrink-0">
                          {item.is_installed ? (
                            <button
                              type="button"
                              disabled={isSelected || saving}
                              onClick={() => void handleSelectModel(item)}
                              className={`rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                                isSelected
                                  ? "border border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                                  : "bg-[#2563EB] text-white hover:bg-[#1D4ED8] disabled:opacity-50"
                              }`}
                            >
                              {isSelected ? "Selected" : "Select"}
                            </button>
                          ) : (
                            <button
                              type="button"
                              disabled={!data.ollama_available || Boolean(downloadingModel)}
                              onClick={() => setPendingDownload(item)}
                              className="rounded-lg border border-sky-500/40 bg-sky-500/10 px-3 py-1.5 text-xs font-medium text-sky-200 transition hover:bg-sky-500/20 disabled:opacity-50"
                            >
                              Download
                            </button>
                          )}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )}

            {rec.warnings.length > 0 && (
              <div className="mt-4 space-y-1 text-[11px] text-amber-300">
                {rec.warnings.map((warning) => (
                  <p key={warning}>⚠ {warning}</p>
                ))}
              </div>
            )}
          </section>

          {/* ==========================================================
              SECTION B — CURRENT SYSTEM AVAILABILITY (Live Snapshot)
          ========================================================== */}
          <section className="rounded-2xl border border-white/10 bg-[#11182B] p-6">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div>
                <p className="text-[11px] font-medium uppercase tracking-wider text-gray-400">
                  Section B · Live Snapshot
                </p>
                <h3 className="mt-1 text-lg font-semibold text-white">
                  Current System Availability
                </h3>
                <p className="mt-1 text-sm text-gray-500">
                  Real-time check of whether your selected model can run comfortably right now. Changes here do not alter Section A.
                </p>
              </div>
              <button
                type="button"
                disabled={refreshingLive}
                onClick={() => void refreshLiveStatus()}
                className="rounded-lg border border-white/10 bg-white/5 px-3 py-1.5 text-xs text-gray-200 transition hover:bg-white/10 disabled:opacity-50"
              >
                {refreshingLive ? "Refreshing…" : "Refresh Live Status"}
              </button>
            </div>

            <div className="mt-5 grid gap-4 md:grid-cols-2">
              {/* Static Hardware Reference */}
              <div className="rounded-xl border border-[#263449] bg-[#0F172A] p-4">
                <div className="flex items-center justify-between">
                  <h4 className="text-sm font-semibold text-white">Hardware Specifications</h4>
                  <span className="text-[11px] text-gray-500">Static</span>
                </div>
                <dl className="mt-3 space-y-1.5 text-xs">
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">OS</dt>
                    <dd className="text-right text-gray-200">
                      {cap.os_name ? `${cap.os_name} ${cap.os_release ?? ""}`.trim() : "Unavailable"}
                    </dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">CPU</dt>
                    <dd className="text-right text-gray-200">
                      {cap.cpu_model ?? "Unavailable"}
                      {cap.logical_processors !== null ? ` · ${cap.logical_processors} threads` : ""}
                    </dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">Total Physical RAM</dt>
                    <dd className="text-right text-gray-200">{formatBytes(cap.total_physical_ram_bytes)}</dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">GPU</dt>
                    <dd className="text-right text-gray-200">
                      {cap.primary_gpu
                        ? `${cap.primary_gpu.name} (${cap.primary_gpu.gpu_type})`
                        : "Unavailable / CPU-only"}
                    </dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">Dedicated VRAM</dt>
                    <dd className="text-right text-gray-200">
                      {formatBytes(cap.primary_gpu?.dedicated_vram_bytes)}
                    </dd>
                  </div>
                </dl>
              </div>

              {/* Dynamic Live Availability */}
              <div className="rounded-xl border border-[#263449] bg-[#0F172A] p-4">
                <div className="flex items-center justify-between">
                  <h4 className="text-sm font-semibold text-white">Live Runtime Status</h4>
                  <span
                    className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                      runtimeStatusBadge(activeRuntimeFit.status).className
                    }`}
                  >
                    {activeRuntimeFit.status_label}
                  </span>
                </div>
                <dl className="mt-3 space-y-1.5 text-xs">
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">Selected Model</dt>
                    <dd className="text-right font-medium text-white">
                      {activeRuntimeFit.model || "None"} ({formatCtx(activeRuntimeFit.num_ctx)})
                    </dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">Available RAM (now)</dt>
                    <dd className="text-right text-gray-200">
                      {formatBytes(activeRuntimeFit.resource_availability.available_physical_ram_bytes)}
                      {activeRuntimeFit.resource_availability.memory_load_pct !== null
                        ? ` (${activeRuntimeFit.resource_availability.memory_load_pct}% load)`
                        : ""}
                    </dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">Available Commit (now)</dt>
                    <dd className="text-right text-gray-200">
                      {formatBytes(activeRuntimeFit.resource_availability.available_commit_bytes)}
                    </dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">Ollama Status</dt>
                    <dd className={activeRuntimeFit.ollama_available ? "text-emerald-300" : "text-amber-300"}>
                      {activeRuntimeFit.ollama_available ? "Connected" : "Unreachable"}
                    </dd>
                  </div>
                  <div className="flex justify-between gap-2">
                    <dt className="text-gray-400">Measured At</dt>
                    <dd className="text-right text-gray-400">
                      {new Date(activeRuntimeFit.measured_at).toLocaleTimeString()}
                    </dd>
                  </div>
                </dl>
              </div>
            </div>

            {(activeRuntimeFit.reasons.length > 0 || activeRuntimeFit.suggestions.length > 0) && (
              <div className="mt-4 rounded-xl border border-[#263449] bg-[#0F172A] p-4 text-xs">
                {activeRuntimeFit.reasons.map((reason) => (
                  <p key={reason} className="text-gray-300">• {reason}</p>
                ))}
                {activeRuntimeFit.suggestions.map((suggestion) => (
                  <p key={suggestion} className="mt-1 text-sky-300">→ {suggestion}</p>
                ))}
              </div>
            )}

            {/* Independent Context Allocation Selector for Current Model */}
            {currentModelEval && (
              <div className="mt-4 rounded-xl border border-[#263449] bg-[#0F172A] p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-xs font-medium text-gray-200">
                    Context Allocation for {currentModelEval.display_name}
                  </p>
                  <p className="text-[11px] text-gray-500">
                    Separate from model choice · larger context adds KV cache memory.
                  </p>
                </div>
                <div className="mt-2.5 grid gap-2 sm:grid-cols-4">
                  {currentModelEval.context_profiles.map((profile) => {
                    const active = current.num_ctx === profile.num_ctx
                    const badge = hardwareFitBadge(profile.fit_status)
                    return (
                      <button
                        key={profile.num_ctx}
                        type="button"
                        disabled={saving || profile.fit_status === "incompatible"}
                        onClick={() => void handleSelectContext(currentModelEval.name, profile.num_ctx)}
                        className={`rounded-lg border p-2.5 text-left transition ${
                          active
                            ? "border-sky-400 bg-sky-500/15"
                            : "border-[#263449] bg-[#0B1020] hover:border-white/20 disabled:opacity-40"
                        }`}
                      >
                        <div className="flex items-center justify-between gap-1">
                          <span className="text-sm font-semibold text-white">{profile.label}</span>
                          <span className={`rounded border px-1.5 py-0.5 text-[10px] ${badge.className}`}>
                            {badge.label.replace(" Fit", "")}
                          </span>
                        </div>
                        <p className="mt-1 text-[11px] text-gray-400">
                          Total: {formatBytes(profile.memory.total_model_bytes)}
                        </p>
                        <p className="text-[10px] text-gray-500">
                          KV: {formatBytes(profile.memory.kv_cache_bytes)} (±{profile.memory.kv_cache_uncertainty_pct}%)
                        </p>
                      </button>
                    )
                  })}
                </div>
              </div>
            )}
          </section>
        </>
      )}
    </div>
  )
}

export default ModelManagerPanel
