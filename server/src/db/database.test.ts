import { mkdtempSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import Database from "better-sqlite3";
import { afterEach, describe, expect, it } from "vitest";
import { applyMigrations } from "./migrations.js";
import { migrations } from "./schema.js";

const tempDirs: string[] = [];

function createTempDbPath(): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), "personaai-migration-test-"));
  tempDirs.push(dir);
  return path.join(dir, "personaai.sqlite");
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) rmSync(dir, { recursive: true, force: true });
  }
});

describe("transactional SQLite schema migrations", () => {
  it("migrates legacy 3-table database without losing existing rows and is idempotent", () => {
    const dbPath = createTempDbPath();
    const legacy = new Database(dbPath);
    legacy.pragma("foreign_keys = ON");
    legacy.exec(migrations[0].sql);
    legacy
      .prepare("INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)")
      .run("chat-1", "Existing chat", "2026-12-25T10:00:00.000Z", "2026-12-25T10:00:00.000Z");
    legacy
      .prepare("INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)")
      .run("msg-1", "Hello legacy", "user", "chat-1", "2026-12-25T10:00:00.000Z");
    legacy
      .prepare("INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)")
      .run("selected_model", "qwen3.5:9b", "2026-12-25T10:00:00.000Z");
    legacy.close();

    const db = new Database(dbPath);
    db.pragma("foreign_keys = ON");
    const firstApplied = applyMigrations(db);
    expect(firstApplied).toEqual([1, 2, 3, 4]);

    const secondApplied = applyMigrations(db);
    expect(secondApplied).toEqual([]);

    const tables = (
      db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").all() as Array<{ name: string }>
    ).map((row) => row.name);
    expect(tables).toEqual([
      "app_settings",
      "archive_jobs",
      "chats",
      "conversation_archive",
      "document_chunks",
      "documents",
      "memory_index",
      "messages",
      "schema_migrations",
      "user_profile",
    ]);

    expect((db.prepare("SELECT COUNT(*) AS c FROM chats").get() as { c: number }).c).toBe(1);
    expect((db.prepare("SELECT COUNT(*) AS c FROM messages").get() as { c: number }).c).toBe(1);
    expect((db.prepare("SELECT COUNT(*) AS c FROM app_settings").get() as { c: number }).c).toBe(1);
    expect(db.pragma("integrity_check", { simple: true })).toBe("ok");
    db.close();
  });

  it("rolls back a failing migration cleanly without leaving partial objects", () => {
    const dbPath = createTempDbPath();
    const db = new Database(dbPath);
    db.pragma("foreign_keys = ON");
    applyMigrations(db, [migrations[0]]);

    const brokenMigration = {
      version: 99,
      name: "broken_migration",
      sql: `
        CREATE TABLE temp_partial (id TEXT PRIMARY KEY);
        INVALID SQL STATEMENT;
      `,
    };
    expect(() => applyMigrations(db, [...migrations, brokenMigration])).toThrow();

    const partialTable = db
      .prepare("SELECT name FROM sqlite_master WHERE type='table' AND name='temp_partial'")
      .get();
    expect(partialTable).toBeUndefined();

    const recorded = db
      .prepare("SELECT version FROM schema_migrations WHERE version = 99")
      .get();
    expect(recorded).toBeUndefined();
    db.close();
  });
});
