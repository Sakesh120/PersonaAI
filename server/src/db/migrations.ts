import type Database from "better-sqlite3";
import { migrations, type SchemaMigration } from "./schema.js";

const SCHEMA_MIGRATIONS_TABLE_SQL = `
  CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
  );
`;

export function applyMigrations(
  db: Database.Database,
  migrationList: readonly SchemaMigration[] = migrations,
): number[] {
  db.exec(SCHEMA_MIGRATIONS_TABLE_SQL);
  const appliedVersions = new Set(
    (
      db.prepare("SELECT version FROM schema_migrations").all() as Array<{ version: number }>
    ).map((row) => row.version)
  );
  const recordMigration = db.prepare(`
    INSERT INTO schema_migrations (version, name, applied_at)
    VALUES (?, ?, ?)
  `);
  const newlyApplied: number[] = [];

  for (const migration of migrationList) {
    if (appliedVersions.has(migration.version)) continue;
    const runMigration = db.transaction(() => {
      db.exec(migration.sql);
      recordMigration.run(migration.version, migration.name, new Date().toISOString());
    });
    runMigration();
    newlyApplied.push(migration.version);
  }
  return newlyApplied;
}
