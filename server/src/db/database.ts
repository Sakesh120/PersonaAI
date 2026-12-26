import { mkdirSync } from "node:fs";
import path from "node:path";
import Database from "better-sqlite3";
import { env } from "../config/env.js";
import { applyMigrations } from "./migrations.js";

export { applyMigrations } from "./migrations.js";

mkdirSync(env.dataDir, { recursive: true });

export const databasePath = path.join(env.dataDir, "personaai.sqlite");
export const database = new Database(databasePath);
database.pragma("foreign_keys = ON");
database.pragma("busy_timeout = 5000");

const appliedMigrations = applyMigrations(database);
if (appliedMigrations.length > 0) {
  console.info("[PersonaAI] Applied SQLite migrations", {
    databasePath,
    versions: appliedMigrations,
  });
}
