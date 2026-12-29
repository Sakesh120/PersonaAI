export interface SchemaMigration {
  version: number;
  name: string;
  sql: string;
}

export const migrations: readonly SchemaMigration[] = [
  {
    version: 1,
    name: "core_chat_and_settings",
    sql: `
      CREATE TABLE IF NOT EXISTS chats (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
      );

      CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        content TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('ai', 'user', 'system')),
        conversation_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES chats(id) ON DELETE CASCADE
      );

      CREATE INDEX IF NOT EXISTS idx_messages_conversation_created
        ON messages (conversation_id, created_at);

      CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
      );
    `,
  },
  {
    version: 2,
    name: "selective_memory_and_documents",
    sql: `
      CREATE TABLE IF NOT EXISTS user_profile (
        id TEXT PRIMARY KEY,
        category TEXT NOT NULL,
        profile_key TEXT NOT NULL,
        value TEXT NOT NULL,
        confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
        evidence TEXT NOT NULL,
        source_message_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        superseded_at TEXT,
        FOREIGN KEY (source_message_id) REFERENCES messages(id) ON DELETE SET NULL
      );

      CREATE UNIQUE INDEX IF NOT EXISTS idx_user_profile_active_key
        ON user_profile (category, profile_key) WHERE superseded_at IS NULL;

      CREATE TABLE IF NOT EXISTS conversation_archive (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        topic TEXT NOT NULL,
        topic_key TEXT NOT NULL,
        summary TEXT NOT NULL,
        important_facts TEXT NOT NULL,
        decisions TEXT NOT NULL,
        reasoning TEXT NOT NULL,
        constraints TEXT NOT NULL,
        unresolved_questions TEXT NOT NULL,
        source_start_message_id TEXT,
        source_end_message_id TEXT,
        source_start_index INTEGER NOT NULL,
        source_end_index INTEGER NOT NULL,
        revision INTEGER NOT NULL CHECK (revision > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES chats(id) ON DELETE CASCADE,
        FOREIGN KEY (source_start_message_id) REFERENCES messages(id) ON DELETE SET NULL,
        FOREIGN KEY (source_end_message_id) REFERENCES messages(id) ON DELETE SET NULL,
        UNIQUE (conversation_id, topic_key)
      );

      CREATE TABLE IF NOT EXISTS memory_index (
        id TEXT PRIMARY KEY,
        archive_chunk_id TEXT NOT NULL UNIQUE,
        conversation_id TEXT NOT NULL,
        topic TEXT NOT NULL,
        topic_key TEXT NOT NULL,
        description TEXT NOT NULL,
        keywords TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('current', 'superseded')),
        embedding_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (archive_chunk_id) REFERENCES conversation_archive(id) ON DELETE CASCADE,
        FOREIGN KEY (conversation_id) REFERENCES chats(id) ON DELETE CASCADE
      );

      CREATE INDEX IF NOT EXISTS idx_memory_index_conversation_status
        ON memory_index (conversation_id, status);

      CREATE TABLE IF NOT EXISTS documents (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
      );

      CREATE TABLE IF NOT EXISTS document_chunks (
        id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL,
        chunk_index INTEGER NOT NULL,
        text TEXT NOT NULL,
        embedding_json TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
        UNIQUE (document_id, chunk_index)
      );

      CREATE INDEX IF NOT EXISTS idx_document_chunks_document_order
        ON document_chunks (document_id, chunk_index);
    `,
  },
  {
    version: 3,
    name: "archive_retry_jobs",
    sql: `
      CREATE TABLE IF NOT EXISTS archive_jobs (
        conversation_id TEXT PRIMARY KEY,
        target_message_count INTEGER NOT NULL CHECK (target_message_count > 0),
        status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed', 'exhausted')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
        last_error TEXT,
        next_retry_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES chats(id) ON DELETE CASCADE
      );

      CREATE INDEX IF NOT EXISTS idx_archive_jobs_status_retry
        ON archive_jobs (status, next_retry_at);
    `,
  },
  {
    version: 4,
    name: "document_file_size",
    sql: `
      ALTER TABLE documents
        ADD COLUMN size INTEGER NOT NULL DEFAULT 0 CHECK (size >= 0);
    `,
  },
  {
    version: 5,
    name: "document_conversation_scope",
    sql: `
      ALTER TABLE documents ADD COLUMN conversation_id TEXT;
      CREATE INDEX IF NOT EXISTS idx_documents_conversation
        ON documents (conversation_id);
    `,
  },
];

export const schema = migrations.map((migration) => migration.sql).join("\n");
