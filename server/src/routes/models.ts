import express from "express";
import { env } from "../config/env.js";
import {
  getPersistedModelSettings,
  savePersistedModelSettings,
} from "../db/settings.repository.js";
import { AIServiceClient } from "../services/ai-service.client.js";

export const router = express.Router();
const aiClient = new AIServiceClient(env.aiServiceUrl);

export async function syncPersistedModelConfig(
  client: AIServiceClient = aiClient
): Promise<boolean> {
  const persisted = getPersistedModelSettings();
  try {
    await client.updateModelConfig({
      model: persisted.model,
      num_ctx: persisted.numCtx,
      context_profile: persisted.contextProfile,
      multitasking_profile: persisted.multitaskingProfile,
      source: persisted.source,
    });
    return true;
  } catch (error) {
    console.warn(
      `[PersonaAI] Could not sync persisted model config to AI service yet: ${
        error instanceof Error ? error.message : String(error)
      }`
    );
    return false;
  }
}

router.get("/hardware", async (req, res, next) => {
  try {
    const refresh = req.query.refresh === "true" || req.query.refresh === "1";
    const report = await aiClient.getHardware(refresh);
    res.json(report);
  } catch (error) {
    next(error);
  }
});

router.get("/models/installed", async (_req, res, next) => {
  try {
    const result = await aiClient.getInstalledModels();
    res.json(result);
  } catch (error) {
    next(error);
  }
});

router.get("/models/catalog", async (_req, res, next) => {
  try {
    const result = await aiClient.getModelCatalog();
    res.json(result);
  } catch (error) {
    next(error);
  }
});

router.get("/models/recommendations", async (req, res, next) => {
  try {
    const refreshHardware =
      req.query.refresh_hardware === "true" || req.query.refresh_hardware === "1";
    const includeCatalog = req.query.include_catalog !== "false";

    const persisted = getPersistedModelSettings();
    const requestedProfile =
      typeof req.query.multitasking_profile === "string" && req.query.multitasking_profile.trim()
        ? req.query.multitasking_profile.trim().toLowerCase()
        : persisted.multitaskingProfile;

    const report = await aiClient.getModelRecommendations({
      refreshHardware,
      includeCatalog,
      multitaskingProfile: requestedProfile,
    });

    const currentConfig =
      (report.current_configuration as Record<string, unknown> | undefined) || {};
    res.json({
      ...report,
      persisted_selection: persisted,
      current_configuration: {
        ...currentConfig,
        model: persisted.model,
        num_ctx: persisted.numCtx,
        context_profile: persisted.contextProfile,
        multitasking_profile: persisted.multitaskingProfile,
      },
    });
  } catch (error) {
    next(error);
  }
});

router.get("/models/runtime-fit", async (req, res, next) => {
  try {
    const persisted = getPersistedModelSettings();
    const model =
      typeof req.query.model === "string" && req.query.model.trim()
        ? req.query.model.trim()
        : persisted.model;
    const numCtx =
      req.query.num_ctx !== undefined ? Number(req.query.num_ctx) : persisted.numCtx;

    if (!Number.isFinite(numCtx) || numCtx < 512 || numCtx > 262144) {
      return res.status(400).json({ error: "num_ctx must be between 512 and 262144" });
    }

    const result = await aiClient.getRuntimeFit({
      model,
      numCtx: Math.trunc(numCtx),
    });
    res.json(result);
  } catch (error) {
    next(error);
  }
});

router.post("/models/check-fit", async (req, res, next) => {
  try {
    const { model, num_ctx } = req.body || {};
    if (typeof model !== "string" || !model.trim()) {
      return res.status(400).json({ error: "model is required" });
    }
    const parsedCtx = Number(num_ctx ?? getPersistedModelSettings().numCtx);
    if (!Number.isFinite(parsedCtx) || parsedCtx < 512 || parsedCtx > 262144) {
      return res.status(400).json({ error: "num_ctx must be between 512 and 262144" });
    }
    const result = await aiClient.checkModelFit({
      model: model.trim(),
      num_ctx: Math.trunc(parsedCtx),
    });
    res.json(result);
  } catch (error) {
    next(error);
  }
});

router.get("/models/config", async (_req, res) => {
  const persisted = getPersistedModelSettings();
  let runtime: Record<string, unknown> | null = null;
  let synced = false;
  try {
    runtime = await aiClient.getModelConfig();
    synced = true;
  } catch {
    synced = false;
  }
  res.json({
    persisted,
    runtime,
    synced,
  });
});

router.put("/models/config", async (req, res) => {
  try {
    const { model, num_ctx, context_profile, multitasking_profile } = req.body || {};
    if (model !== undefined && (typeof model !== "string" || !model.trim())) {
      return res.status(400).json({ error: "model must be a non-empty string" });
    }
    if (
      num_ctx !== undefined &&
      (!Number.isFinite(Number(num_ctx)) || Number(num_ctx) < 512 || Number(num_ctx) > 262144)
    ) {
      return res.status(400).json({ error: "num_ctx must be between 512 and 262144" });
    }

    // Persist FIRST in SQLite so user's explicit selection & profile survive restarts even if ai-service is down.
    const persisted = savePersistedModelSettings({
      model: typeof model === "string" ? model.trim() : undefined,
      numCtx: num_ctx !== undefined ? Number(num_ctx) : undefined,
      contextProfile: typeof context_profile === "string" ? context_profile : undefined,
      multitaskingProfile:
        typeof multitasking_profile === "string" ? multitasking_profile : undefined,
    });

    try {
      const updated = await aiClient.updateModelConfig({
        model: persisted.model,
        num_ctx: persisted.numCtx,
        context_profile: persisted.contextProfile,
        multitasking_profile: persisted.multitaskingProfile,
        source: "user",
      });
      return res.json({
        persisted,
        synced: true,
        ...updated,
      });
    } catch (error) {
      return res.status(200).json({
        persisted,
        synced: false,
        warning:
          error instanceof Error
            ? `Selection saved locally, but could not sync to AI service yet: ${error.message}`
            : "Selection saved locally, but AI service is unreachable.",
      });
    }
  } catch (error) {
    return res.status(400).json({
      error: error instanceof Error ? error.message : "Invalid configuration",
    });
  }
});

router.post("/models/pull", async (req, res, next) => {
  const abortController = new AbortController();
  res.on("close", () => {
    if (!res.writableEnded) abortController.abort();
  });

  try {
    const { model } = req.body || {};
    if (typeof model !== "string" || !model.trim()) {
      return res.status(400).json({ error: "model name is required" });
    }

    const upstream = await aiClient.pullModelStream(model.trim(), abortController.signal);
    if (!upstream.ok) {
      const errorText = await upstream.text();
      return res.status(upstream.status).send(errorText || upstream.statusText);
    }
    if (!upstream.body) {
      return res.status(502).json({ error: "AI service returned no pull stream" });
    }

    res.setHeader("Content-Type", "application/x-ndjson; charset=utf-8");
    res.setHeader("Cache-Control", "no-cache, no-transform");
    res.setHeader("Connection", "keep-alive");
    res.setHeader("X-Accel-Buffering", "no");
    res.flushHeaders();

    const reader = upstream.body.getReader();
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (abortController.signal.aborted || res.destroyed) break;
        res.write(Buffer.from(value));
      }
    } finally {
      reader.releaseLock();
    }

    if (!res.writableEnded && !res.destroyed) {
      res.end();
    }
  } catch (error) {
    if (abortController.signal.aborted) {
      if (!res.writableEnded) res.end();
      return;
    }
    if (res.headersSent) {
      res.destroy(error instanceof Error ? error : undefined);
      return;
    }
    next(error);
  }
});
