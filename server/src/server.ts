import { app } from "./app.js";
import { env } from "./config/env.js";
import { syncPersistedModelConfig } from "./routes/models.js";

app.listen(env.port, () => {
  console.log(`API listening on http://localhost:${env.port}`);
  void syncPersistedModelConfig();
});
