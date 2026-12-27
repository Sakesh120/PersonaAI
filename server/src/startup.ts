import { retryPendingArchiveJobs } from "./routes/chat.js";
import { syncPersistedModelConfig } from "./routes/models.js";

export async function initializeServer(): Promise<number> {
  await syncPersistedModelConfig();
  return retryPendingArchiveJobs();
}
