import { mkdtempSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import type { AIServiceClient } from "../services/ai-service.client.js";

let tempDir = "";

describe("settings persistence and model config sync", () => {
  let settingsRepo: typeof import("../db/settings.repository.js");
  let modelsRoute: typeof import("./models.js");
  let dbModule: typeof import("../db/database.js");

  beforeAll(async () => {
    tempDir = mkdtempSync(path.join(os.tmpdir(), "personaai-settings-test-"));
    process.env.DATA_DIR = tempDir;
    vi.resetModules();
    dbModule = await import("../db/database.js");
    settingsRepo = await import("../db/settings.repository.js");
    modelsRoute = await import("./models.js");
  });

  afterAll(() => {
    dbModule.database.close();
    rmSync(tempDir, { recursive: true, force: true });
    delete process.env.DATA_DIR;
  });

  it("returns env default before any user selection is persisted", () => {
    const initial = settingsRepo.getPersistedModelSettings();
    expect(initial.source).toBe("env_default");
    expect(initial.model).toBe("qwen3.5:9b");
    expect(initial.numCtx).toBe(4096);
    expect(initial.multitaskingProfile).toBe("balanced");
  });

  it("test_11_persists selected model, context window, and multitasking profile across restart", async () => {
    const saved = settingsRepo.savePersistedModelSettings({
      model: "qwen3:4b",
      numCtx: 2048,
      contextProfile: "compact",
      multitaskingProfile: "heavy",
    });

    expect(saved.source).toBe("persisted");
    expect(saved.model).toBe("qwen3:4b");
    expect(saved.numCtx).toBe(2048);
    expect(saved.contextProfile).toBe("compact");
    expect(saved.multitaskingProfile).toBe("heavy");
    expect(saved.updatedAt).toBeTruthy();

    // Simulate application restart by closing and reopening the SQLite database file
    dbModule.database.close();
    vi.resetModules();
    dbModule = await import("../db/database.js");
    settingsRepo = await import("../db/settings.repository.js");
    modelsRoute = await import("./models.js");

    const reloaded = settingsRepo.getPersistedModelSettings();
    expect(reloaded.source).toBe("persisted");
    expect(reloaded.model).toBe("qwen3:4b");
    expect(reloaded.numCtx).toBe(2048);
    expect(reloaded.contextProfile).toBe("compact");
    expect(reloaded.multitaskingProfile).toBe("heavy");
  });

  it("preserves persisted model and profile when syncing to AI service fails", async () => {
    const failingClient = {
      updateModelConfig: vi.fn().mockRejectedValue(new Error("ai-service offline")),
    } as unknown as AIServiceClient;

    const synced = await modelsRoute.syncPersistedModelConfig(failingClient);
    expect(synced).toBe(false);
    expect(failingClient.updateModelConfig).toHaveBeenCalledWith({
      model: "qwen3:4b",
      num_ctx: 2048,
      context_profile: "compact",
      multitasking_profile: "heavy",
      source: "persisted",
    });
    expect(settingsRepo.getPersistedModelSettings().model).toBe("qwen3:4b");
    expect(settingsRepo.getPersistedModelSettings().multitaskingProfile).toBe("heavy");
  });

  it("rejects invalid context window, empty model name, or invalid multitasking profile", () => {
    expect(() => settingsRepo.savePersistedModelSettings({ model: "   " })).toThrow();
    expect(() => settingsRepo.savePersistedModelSettings({ numCtx: 64 })).toThrow();
    expect(() => settingsRepo.savePersistedModelSettings({ numCtx: 999999 })).toThrow();
    expect(() =>
      settingsRepo.savePersistedModelSettings({ multitaskingProfile: "extreme" })
    ).toThrow();
  });
});
