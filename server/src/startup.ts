import { retryPendingArchiveJobs } from "./routes/chat.js";
import { syncPersistedModelConfig } from "./routes/models.js";

export async function initializeServer(): Promise<number> {
  await syncPersistedModelConfig();
  const recovered = await retryPendingArchiveJobs();
  const timer = setInterval(() => {
    void retryPendingArchiveJobs().catch((error) => {
      console.error("[PersonaAI] Live archive retry worker failed:", error);
    });
  }, 30_000);
  timer.unref?.();
  return recovered;
}
