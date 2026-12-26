import { database } from "./database.js";
import { env } from "../config/env.js";

export type MultitaskingProfile = "light" | "balanced" | "heavy";

const VALID_MULTITASKING_PROFILES: ReadonlySet<string> = new Set([
  "light",
  "balanced",
  "heavy",
]);

export interface PersistedModelSettings {
  model: string;
  numCtx: number;
  contextProfile: string;
  multitaskingProfile: MultitaskingProfile;
  updatedAt: string | null;
  source: "persisted" | "env_default";
}

const KEY_MODEL = "selected_model";
const KEY_NUM_CTX = "selected_num_ctx";
const KEY_CONTEXT_PROFILE = "selected_context_profile";
const KEY_MULTITASKING_PROFILE = "selected_multitasking_profile";

export function normalizeMultitaskingProfile(value: string | undefined): MultitaskingProfile {
  if (!value) return "balanced";
  const cleaned = value.trim().toLowerCase();
  if (VALID_MULTITASKING_PROFILES.has(cleaned)) {
    return cleaned as MultitaskingProfile;
  }
  throw new Error("multitasking_profile must be 'light', 'balanced', or 'heavy'");
}

export function getSetting(key: string): { value: string; updated_at: string } | undefined {
  const stmt = database.prepare<[string], { value: string; updated_at: string }>(
    "SELECT value, updated_at FROM app_settings WHERE key = ?"
  );
  return stmt.get(key);
}

export function setSetting(key: string, value: string): string {
  const updatedAt = new Date().toISOString();
  database
    .prepare(
      `INSERT INTO app_settings (key, value, updated_at)
       VALUES (?, ?, ?)
       ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at`
    )
    .run(key, value, updatedAt);
  return updatedAt;
}

export function getPersistedModelSettings(): PersistedModelSettings {
  const modelRow = getSetting(KEY_MODEL);
  const ctxRow = getSetting(KEY_NUM_CTX);
  const profileRow = getSetting(KEY_CONTEXT_PROFILE);
  const multiRow = getSetting(KEY_MULTITASKING_PROFILE);

  const parsedCtx = ctxRow ? Number.parseInt(ctxRow.value, 10) : Number.NaN;
  let multitaskingProfile: MultitaskingProfile = "balanced";
  if (multiRow && VALID_MULTITASKING_PROFILES.has(multiRow.value.trim().toLowerCase())) {
    multitaskingProfile = multiRow.value.trim().toLowerCase() as MultitaskingProfile;
  }

  const hasPersisted = Boolean(
    modelRow || multiRow || (Number.isFinite(parsedCtx) && parsedCtx >= 512)
  );

  return {
    model: modelRow?.value?.trim() || env.model,
    numCtx:
      Number.isFinite(parsedCtx) && parsedCtx >= 512 && parsedCtx <= 262144
        ? parsedCtx
        : env.numCtx,
    contextProfile: profileRow?.value?.trim() || "balanced",
    multitaskingProfile,
    updatedAt:
      modelRow?.updated_at ||
      ctxRow?.updated_at ||
      multiRow?.updated_at ||
      profileRow?.updated_at ||
      null,
    source: hasPersisted ? "persisted" : "env_default",
  };
}

export function savePersistedModelSettings(input: {
  model?: string;
  numCtx?: number;
  contextProfile?: string;
  multitaskingProfile?: string;
}): PersistedModelSettings {
  if (input.model !== undefined) {
    const cleaned = input.model.trim();
    if (!cleaned) {
      throw new Error("model must be a non-empty string");
    }
    setSetting(KEY_MODEL, cleaned);
  }
  if (input.numCtx !== undefined) {
    const parsed = Math.trunc(input.numCtx);
    if (!Number.isFinite(parsed) || parsed < 512 || parsed > 262144) {
      throw new Error("num_ctx must be between 512 and 262144");
    }
    setSetting(KEY_NUM_CTX, String(parsed));
  }
  if (input.contextProfile !== undefined) {
    setSetting(KEY_CONTEXT_PROFILE, input.contextProfile.trim() || "balanced");
  }
  if (input.multitaskingProfile !== undefined) {
    setSetting(KEY_MULTITASKING_PROFILE, normalizeMultitaskingProfile(input.multitaskingProfile));
  }
  return getPersistedModelSettings();
}
