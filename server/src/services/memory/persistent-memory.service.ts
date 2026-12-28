import { randomUUID } from "node:crypto";
import { database } from "../../db/database.js";
import type { ChatMessage } from "../../db/chat.repository.js";
import { cosineSimilarity, tokenize } from "../rag/relevance.js";

export interface ArchiveChunkInput {
  topic: string;
  summary: string;
  importantFacts: string[];
  decisions: string[];
  reasoning: string[];
  constraints: string[];
  unresolvedQuestions: string[];
  sourceStartIndex: number;
  sourceEndIndex: number;
  status?: "current" | "superseded";
  embedding?: number[] | null;
}

interface ArchiveChunkRow {
  id: string;
  conversation_id: string;
  topic: string;
  topic_key: string;
  summary: string;
  important_facts: string;
  decisions: string;
  reasoning: string;
  constraints: string;
  unresolved_questions: string;
  source_start_message_id: string | null;
  source_end_message_id: string | null;
  source_start_index: number;
  source_end_index: number;
  revision: number;
  created_at: string;
  updated_at: string;
  index_status?: "current" | "superseded" | null;
}

interface ProfileRow {
  id: string;
  category: string;
  profile_key: string;
  value: string;
  confidence: number;
  evidence: string;
  source_message_id: string | null;
  created_at: string;
  updated_at: string;
  superseded_at: string | null;
}

function topicKey(topic: string): string {
  return topic.normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
}

function serializeList(value: string[]): string {
  return JSON.stringify(value.filter((item) => typeof item === "string" && item.trim()));
}

function parseList(value: string): string[] {
  const parsed: unknown = JSON.parse(value);
  if (!Array.isArray(parsed) || !parsed.every((item) => typeof item === "string")) {
    throw new Error("Stored archive list is invalid");
  }
  return parsed;
}

function validChunk(chunk: ArchiveChunkInput): boolean {
  return typeof chunk.topic === "string" && Boolean(chunk.topic.trim())
    && typeof chunk.summary === "string" && Boolean(chunk.summary.trim())
    && Number.isInteger(chunk.sourceStartIndex)
    && Number.isInteger(chunk.sourceEndIndex)
    && chunk.sourceStartIndex >= 0
    && chunk.sourceEndIndex >= chunk.sourceStartIndex
    && [chunk.importantFacts, chunk.decisions, chunk.reasoning, chunk.constraints,
      chunk.unresolvedQuestions].every((items) =>
        Array.isArray(items) && items.every((item) => typeof item === "string")
      )
    && (chunk.status === undefined || chunk.status === "current" || chunk.status === "superseded")
    && (chunk.embedding == null || (
      Array.isArray(chunk.embedding)
      && chunk.embedding.length > 0
      && chunk.embedding.every((value) => Number.isFinite(value))
    ));
}

function toArchiveRecord(row: ArchiveChunkRow) {
  return {
    id: row.id,
    conversationId: row.conversation_id,
    topic: row.topic,
    summary: row.summary,
    importantFacts: parseList(row.important_facts),
    decisions: parseList(row.decisions),
    reasoning: parseList(row.reasoning),
    constraints: parseList(row.constraints),
    unresolvedQuestions: parseList(row.unresolved_questions),
    sourceStartMessageId: row.source_start_message_id,
    sourceEndMessageId: row.source_end_message_id,
    sourceStartIndex: row.source_start_index,
    sourceEndIndex: row.source_end_index,
    revision: row.revision,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
}

export function listUserProfile(): ReturnType<typeof profileRecord>[] {
  const rows = database.prepare(`
    SELECT * FROM user_profile
    WHERE superseded_at IS NULL
    ORDER BY category, profile_key
  `).all() as ProfileRow[];
  return rows.map(profileRecord);
}

function profileRecord(row: ProfileRow) {
  return {
    id: row.id,
    category: row.category,
    key: row.profile_key,
    value: row.value,
    confidence: row.confidence,
    evidence: row.evidence,
    sourceMessageId: row.source_message_id,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
}

export function updateUserProfileEntry(input: {
  category: string;
  key: string;
  value: string;
  confidence?: number;
  evidence?: string;
  sourceMessageId?: string | null;
}) {
  const category = input.category.trim().toLowerCase();
  const key = input.key.trim().toLowerCase();
  const value = input.value.trim();
  const confidence = input.confidence ?? 1;
  if (!category || !key || !value) throw new Error("category, key, and value are required");
  if (category.length > 80 || key.length > 80 || value.length > 500) {
    throw new Error("profile category, key, or value exceeds the supported length");
  }
  if (!Number.isFinite(confidence) || confidence < 0 || confidence > 1) {
    throw new Error("confidence must be between 0 and 1");
  }

  const now = new Date().toISOString();
  const update = database.transaction(() => {
    const existing = database.prepare(`
      SELECT * FROM user_profile
      WHERE category = ? AND profile_key = ? AND superseded_at IS NULL
    `).get(category, key) as ProfileRow | undefined;

    if (existing) {
      database.prepare(`
        UPDATE user_profile SET
          value = ?, confidence = ?, evidence = ?, source_message_id = ?, updated_at = ?
        WHERE id = ?
      `).run(value, confidence, input.evidence?.trim() || "User-provided update",
        input.sourceMessageId ?? null, now, existing.id);
      return existing.id;
    }

    const id = randomUUID();
    database.prepare(`
      INSERT INTO user_profile (
        id, category, profile_key, value, confidence, evidence, source_message_id,
        created_at, updated_at, superseded_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
    `).run(id, category, key, value, confidence,
      input.evidence?.trim() || "User-provided update", input.sourceMessageId ?? null, now, now);
    return id;
  });
  const id = update();
  return profileRecord(database.prepare("SELECT * FROM user_profile WHERE id = ?").get(id) as ProfileRow);
}

export function supersedeUserProfileEntry(id: string): boolean {
  const result = database.prepare(`
    UPDATE user_profile SET superseded_at = ?, updated_at = ?
    WHERE id = ? AND superseded_at IS NULL
  `).run(new Date().toISOString(), new Date().toISOString(), id);
  return result.changes === 1;
}

export function learnExplicitPreference(message: string, sourceMessageId: string): void {
  const trimmed = message.trim();
  if (!trimmed || /\b(today|this time|for now|just once|temporarily)\b/i.test(trimmed)) return;
  const match = trimmed.match(
    /^(?:actually,?\s*)?(?:please\s+)?(?:always\s+)?(?:remember\s+that\s+)?(?:i\s+prefer|i\s+like|i\s+work best with|when explaining(?: things)?,?\s+(?:please\s+)?use)\s+(.{8,240})[.!?]?$/i
  );
  if (!match) return;

  const preference = match[1].trim().replace(/[.!?]+$/, "");
  const category = /\b(learn|study|teach|course|resource)\b/i.test(preference)
    ? "learning"
    : /\b(explain\w*|concept\w*|detail\w*|format\w*|bullet\w*|paragraph\w*|concise|brief|response|answer)\b/i.test(preference)
      ? "communication"
      : /\b(code|coding|program|develop|work|workflow)\b/i.test(preference)
        ? "working"
        : /\b(language|english|spanish|french|german)\b/i.test(preference)
          ? "language"
          : null;
  if (!category) return;

  updateUserProfileEntry({
    category,
    key: category,
    value: preference,
    confidence: 1,
    evidence: `Explicit preference: ${trimmed}`,
    sourceMessageId,
  });
}

export function retrieveRelevantProfileScored(query: string, limit = 5) {
  const terms = tokenize(query);
  const all = listUserProfile();
  if (!terms.length) return [];
  const requestsProfile = /\b(my|user|personal)\s+(preference|profile|style)s?\b/i.test(query);
  return all
    .map((item) => ({
      item,
      score: requestsProfile ? 1 : terms.reduce((score, term) =>
        score + (tokenize(`${item.category} ${item.key} ${item.value}`).includes(term) ? 1 : 0), 0),
    }))
    .filter((entry) => entry.score > 0)
    .sort((a, b) => b.score - a.score || b.item.updatedAt.localeCompare(a.item.updatedAt))
    .slice(0, Math.max(1, Math.min(limit, 20)))
    .map(({ item, score }) => ({ ...item, relevance: score }));
}

export function retrieveRelevantProfile(query: string, limit = 5) {
  return retrieveRelevantProfileScored(query, limit).map(({ relevance: _relevance, ...item }) => item);
}

export function saveArchiveChunks(
  conversationId: string,
  chunks: ArchiveChunkInput[],
  messages: ChatMessage[],
) {
  if (!chunks.length || chunks.some((chunk) => !validChunk(chunk))) {
    throw new Error("Archive update must contain valid, non-empty topic chunks");
  }
  const now = new Date().toISOString();
  const save = database.transaction(() => {
    const savedIds: string[] = [];
    for (const chunk of chunks) {
      const key = topicKey(chunk.topic);
      if (!key) throw new Error("Archive topic must contain searchable text");
      const start = messages[chunk.sourceStartIndex];
      const end = messages[chunk.sourceEndIndex];
      if (!start || !end) throw new Error("Archive source range cannot be resolved to stored messages");
      const existing = database.prepare(`
        SELECT id FROM conversation_archive WHERE conversation_id = ? AND topic_key = ?
      `).get(conversationId, key) as { id: string } | undefined;
      const id = existing?.id ?? randomUUID();
      const serialized = [
        serializeList(chunk.importantFacts),
        serializeList(chunk.decisions),
        serializeList(chunk.reasoning),
        serializeList(chunk.constraints),
        serializeList(chunk.unresolvedQuestions),
      ];

      database.prepare(`
        INSERT INTO conversation_archive (
          id, conversation_id, topic, topic_key, summary, important_facts, decisions,
          reasoning, constraints, unresolved_questions, source_start_message_id,
          source_end_message_id, source_start_index, source_end_index, revision,
          created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
        ON CONFLICT(conversation_id, topic_key) DO UPDATE SET
          topic = excluded.topic,
          summary = excluded.summary,
          important_facts = excluded.important_facts,
          decisions = excluded.decisions,
          reasoning = excluded.reasoning,
          constraints = excluded.constraints,
          unresolved_questions = excluded.unresolved_questions,
          source_start_message_id = excluded.source_start_message_id,
          source_end_message_id = excluded.source_end_message_id,
          source_start_index = excluded.source_start_index,
          source_end_index = excluded.source_end_index,
          revision = conversation_archive.revision + 1,
          updated_at = excluded.updated_at
      `).run(id, conversationId, chunk.topic.trim(), key, chunk.summary.trim(),
        ...serialized, start?.id ?? null, end?.id ?? null,
        chunk.sourceStartIndex, chunk.sourceEndIndex, now, now);

      if (chunk.status !== "superseded") {
        database.prepare(`
          UPDATE memory_index SET status = 'superseded', updated_at = ?
          WHERE topic_key = ? AND status = 'current' AND conversation_id != ?
        `).run(now, key, conversationId);
      }
      const indexText = `${chunk.topic} ${chunk.summary} ${chunk.importantFacts.join(" ")} ${chunk.decisions.join(" ")}`;
      const keywords = [...new Set(tokenize(indexText))];
      database.prepare(`
        INSERT INTO memory_index (
          id, archive_chunk_id, conversation_id, topic, topic_key, description, keywords,
          status, embedding_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(archive_chunk_id) DO UPDATE SET
          topic = excluded.topic,
          topic_key = excluded.topic_key,
          description = excluded.description,
          keywords = excluded.keywords,
          status = excluded.status,
          embedding_json = excluded.embedding_json,
          updated_at = excluded.updated_at
      `).run(id, id, conversationId, chunk.topic.trim(), key, chunk.summary.trim(),
        JSON.stringify(keywords), chunk.status ?? "current",
        chunk.embedding ? JSON.stringify(chunk.embedding) : null, now, now);
      savedIds.push(id);
    }
    return savedIds;
  });

  return save().map((id) => {
    const row = database.prepare("SELECT * FROM conversation_archive WHERE id = ?")
      .get(id) as ArchiveChunkRow;
    return toArchiveRecord(row);
  });
}

export function retrieveConversationMemories(
  query: string,
  limit = 5,
  queryEmbedding?: number[],
  filters?: { conversationId?: string; topic?: string },
) {
  const terms = tokenize(query);
  if (!terms.length) return [];
  const includeSuperseded = /\b(previous|earlier|old|original|historic|historical|before|used to|superseded|what did we|why did we|what was the earlier)\b/i.test(query);
  const topicFilter = filters?.topic ? topicKey(filters.topic) : null;
  const rows = database.prepare(`
    SELECT a.*, i.topic AS index_topic, i.description AS index_description,
      i.keywords AS index_keywords, i.status AS index_status,
      i.embedding_json AS index_embedding
    FROM memory_index i
    JOIN conversation_archive a ON a.id = i.archive_chunk_id
    WHERE (i.status = 'current' OR ? = 1)
      AND (? IS NULL OR i.conversation_id = ?)
      AND (? IS NULL OR i.topic_key = ?)
    ORDER BY i.updated_at DESC
  `).all(
    includeSuperseded ? 1 : 0,
    filters?.conversationId ?? null,
    filters?.conversationId ?? null,
    topicFilter,
    topicFilter,
  ) as Array<ArchiveChunkRow & {
    index_topic: string;
    index_description: string;
    index_keywords: string;
    index_status: "current" | "superseded";
    index_embedding: string | null;
  }>;

  return rows
    .map((row) => {
      const indexedWords = new Set(tokenize(
        `${row.index_topic} ${row.index_description} ${row.index_keywords}`
      ));
      const contentWords = new Set(tokenize(
        `${row.summary} ${parseList(row.important_facts).join(" ")} ${parseList(row.decisions).join(" ")}`
      ));
      const keywordScore = terms.reduce((sum, term) =>
        sum + (indexedWords.has(term) ? 2 : 0) + (contentWords.has(term) ? 1 : 0), 0);
      let semanticSimilarity = 0;
      if (queryEmbedding && row.index_embedding) {
        const stored: unknown = JSON.parse(row.index_embedding);
        if (
          Array.isArray(stored)
          && stored.length === queryEmbedding.length
          && stored.every((value) => typeof value === "number" && Number.isFinite(value))
        ) {
          semanticSimilarity = cosineSimilarity(queryEmbedding, stored as number[]);
        }
      }
      return { row, keywordScore, semanticSimilarity, score: keywordScore + semanticSimilarity * 3 };
    })
    .filter(({ keywordScore, semanticSimilarity }) =>
      keywordScore > 0 || semanticSimilarity >= 0.35
    )
    .sort((a, b) => b.score - a.score || b.row.updated_at.localeCompare(a.row.updated_at))
    .slice(0, limit)
    .map(({ row, score, semanticSimilarity }) => ({
      ...toArchiveRecord(row),
      relevance: score,
      semanticSimilarity,
      status: row.index_status,
      provenance: {
        conversationId: row.conversation_id,
        sourceStartIndex: row.source_start_index,
        sourceEndIndex: row.source_end_index,
        sourceStartMessageId: row.source_start_message_id,
        sourceEndMessageId: row.source_end_message_id,
      },
    }));
}

export function getConversationArchive(conversationId: string) {
  const rows = database.prepare(`
    SELECT a.*, i.status AS index_status
    FROM conversation_archive a
    LEFT JOIN memory_index i ON i.archive_chunk_id = a.id
    WHERE a.conversation_id = ?
    ORDER BY a.source_start_index, a.topic_key
  `).all(conversationId) as ArchiveChunkRow[];
  return rows.map((row) => ({
    ...toArchiveRecord(row),
    status: row.index_status ?? "current",
  }));
}

export function getMemoryCounts() {
  const profile = database.prepare(
    "SELECT COUNT(*) AS count FROM user_profile WHERE superseded_at IS NULL"
  ).get() as { count: number };
  const archive = database.prepare(
    "SELECT COUNT(*) AS count FROM conversation_archive"
  ).get() as { count: number };
  const index = database.prepare(
    "SELECT COUNT(*) AS count FROM memory_index"
  ).get() as { count: number };
  const embedded = database.prepare(
    "SELECT COUNT(*) AS count FROM memory_index WHERE embedding_json IS NOT NULL"
  ).get() as { count: number };
  return {
    profileRecords: profile.count,
    archiveChunks: archive.count,
    indexRecords: index.count,
    embeddedIndexRecords: embedded.count,
  };
}
