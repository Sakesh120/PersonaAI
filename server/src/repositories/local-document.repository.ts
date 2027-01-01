import { randomUUID } from "node:crypto";
import { database } from "../db/database.js";
import { cosineSimilarity, tokenize } from "../services/rag/relevance.js";

export interface DocumentChunkInput {
  text: string;
  embedding?: number[] | null;
}

interface DocumentRow {
  id: string;
  name: string;
  mime_type: string;
  size: number;
  conversation_id: string | null;
  created_at: string;
  updated_at: string;
  chunk_count: number;
}

interface DocumentChunkRow {
  id: string;
  document_id: string;
  chunk_index: number;
  name: string;
  text: string;
  embedding_json: string | null;
  created_at: string;
}

function documentRecord(row: DocumentRow) {
  return {
    id: row.id,
    name: row.name,
    mimeType: row.mime_type,
    size: row.size,
    conversationId: row.conversation_id,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
    chunkCount: row.chunk_count,
  };
}

export function createLocalDocument(
  name: string,
  mimeType: string,
  chunks: DocumentChunkInput[],
  size = 0,
  conversationId?: string,
) {
  if (!name.trim() || !mimeType.trim() || !chunks.length || !Number.isSafeInteger(size) || size < 0) {
    throw new Error("Document name, media type, size, and at least one text chunk are required");
  }
  if (chunks.some((chunk) =>
    !chunk.text.trim()
    || (chunk.embedding != null
      && (!chunk.embedding.length || chunk.embedding.some((value) => !Number.isFinite(value))))
  )) {
    throw new Error("Document chunks and embeddings must be valid");
  }

  const id = randomUUID();
  const now = new Date().toISOString();
  const save = database.transaction(() => {
    database.prepare(`
      INSERT INTO documents (id, name, mime_type, size, conversation_id, created_at, updated_at)
      VALUES (?, ?, ?, ?, ?, ?, ?)
    `).run(id, name.trim(), mimeType, size, conversationId?.trim() || null, now, now);
    const insertChunk = database.prepare(`
      INSERT INTO document_chunks (id, document_id, chunk_index, text, embedding_json, created_at)
      VALUES (?, ?, ?, ?, ?, ?)
    `);
    chunks.forEach((chunk, index) => insertChunk.run(
      randomUUID(),
      id,
      index,
      chunk.text.trim(),
      chunk.embedding ? JSON.stringify(chunk.embedding) : null,
      now,
    ));
  });
  save();
  return getLocalDocument(id);
}

export function listLocalDocuments(conversationId?: string) {
  const rows = database.prepare(`
    SELECT d.id, d.name, d.mime_type, d.size, d.conversation_id, d.created_at, d.updated_at,
      COUNT(c.id) AS chunk_count
    FROM documents d
    LEFT JOIN document_chunks c ON c.document_id = d.id
    WHERE ? IS NULL OR d.conversation_id IS NULL OR d.conversation_id = ?
    GROUP BY d.id
    ORDER BY d.created_at DESC
  `).all(conversationId ?? null, conversationId ?? null) as DocumentRow[];
  return rows.map(documentRecord);
}

export function getLocalDocument(id: string) {
  const row = database.prepare(`
    SELECT d.id, d.name, d.mime_type, d.size, d.conversation_id, d.created_at, d.updated_at,
      COUNT(c.id) AS chunk_count
    FROM documents d
    LEFT JOIN document_chunks c ON c.document_id = d.id
    WHERE d.id = ?
    GROUP BY d.id
  `).get(id) as DocumentRow | undefined;
  return row ? documentRecord(row) : undefined;
}

export function deleteLocalDocument(id: string): boolean {
  return database.prepare("DELETE FROM documents WHERE id = ?").run(id).changes === 1;
}

export function getDocumentEmbeddingCount(): number {
  return (database.prepare(`
    SELECT COUNT(*) AS count FROM document_chunks WHERE embedding_json IS NOT NULL
  `).get() as { count: number }).count;
}

export function getDocumentCounts() {
  const documents = database.prepare("SELECT COUNT(*) AS count FROM documents").get() as { count: number };
  const chunks = database.prepare("SELECT COUNT(*) AS count FROM document_chunks").get() as { count: number };
  const embeddings = getDocumentEmbeddingCount();
  return { documents: documents.count, documentChunks: chunks.count, embeddedDocumentChunks: embeddings };
}

export function getDocumentAvailability(conversationId: string) {
  const row = database.prepare(`
    SELECT
      COUNT(DISTINCT d.id) AS documents,
      COUNT(c.id) AS documentChunks,
      SUM(CASE WHEN c.embedding_json IS NOT NULL THEN 1 ELSE 0 END) AS embeddedDocumentChunks
    FROM documents d
    JOIN document_chunks c ON c.document_id = d.id
    WHERE d.conversation_id IS NULL OR d.conversation_id = ?
  `).get(conversationId) as {
    documents: number;
    documentChunks: number;
    embeddedDocumentChunks: number | null;
  };
  return {
    documents: row.documents,
    documentChunks: row.documentChunks,
    embeddedDocumentChunks: row.embeddedDocumentChunks ?? 0,
  };
}

export function searchLocalDocuments(
  query: string,
  limit = 5,
  queryEmbedding?: number[],
  conversationId?: string,
) {
  const terms = tokenize(query);
  if (!terms.length) return [];
  const rows = database.prepare(`
    SELECT c.id, c.document_id, c.chunk_index, d.name, c.text, c.embedding_json, c.created_at
    FROM document_chunks c
    JOIN documents d ON d.id = c.document_id
    WHERE ? IS NULL OR d.conversation_id IS NULL OR d.conversation_id = ?
  `).all(conversationId ?? null, conversationId ?? null) as DocumentChunkRow[];

  return rows
    .map((row) => {
      const words = new Set(tokenize(`${row.name} ${row.text}`));
      const keywordScore = terms.reduce((score, term) => score + (words.has(term) ? 1 : 0), 0);
      let semanticSimilarity = 0;
      if (queryEmbedding && row.embedding_json) {
        const embedding: unknown = JSON.parse(row.embedding_json);
        if (
          Array.isArray(embedding)
          && embedding.length === queryEmbedding.length
          && embedding.every((value) => typeof value === "number" && Number.isFinite(value))
        ) {
          semanticSimilarity = cosineSimilarity(queryEmbedding, embedding as number[]);
        }
      }
      return {
        id: row.id,
        documentId: row.document_id,
        chunkIndex: row.chunk_index,
        name: row.name,
        text: row.text,
        createdAt: row.created_at,
        keywordScore,
        semanticSimilarity,
        score: keywordScore + semanticSimilarity * 3,
      };
    })
    .filter((result) => result.keywordScore > 0 || result.semanticSimilarity >= 0.35)
    .sort((a, b) => b.score - a.score)
    .slice(0, Math.max(1, Math.min(limit, 20)))
    .map(({ keywordScore: _keywordScore, ...result }) => result);
}
