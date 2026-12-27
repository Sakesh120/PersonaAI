import { app } from "./app.js";
import { env } from "./config/env.js";
import { initializeServer } from "./startup.js";

app.listen(env.port, () => {
  console.log(`API listening on http://localhost:${env.port}`);
  void initializeServer().catch((error) => {
    console.error("[PersonaAI] Could not complete startup initialization:", error);
  });
});
