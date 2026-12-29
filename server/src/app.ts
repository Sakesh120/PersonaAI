import express from "express";
import cors from "cors";
import multer from "multer";
import { env } from "./config/env.js";
import { AIServiceClient } from "./services/ai-service.client.js";
import { router as chatRoutes } from "./routes/chat.js";
import { router as modelsRoutes } from "./routes/models.js";
import { getPersistedModelSettings } from "./db/settings.repository.js";
import { getChat } from "./db/chat.repository.js";
import {
  getConversationArchive,
  getMemoryCounts,
  listUserProfile,
  retrieveConversationMemories,
  supersedeUserProfileEntry,
  updateUserProfileEntry,
} from "./services/memory/persistent-memory.service.js";
import {
  createLocalDocument,
  deleteLocalDocument,
  getDocumentCounts,
  getDocumentEmbeddingCount,
  getLocalDocument,
  listLocalDocuments,
  searchLocalDocuments,
} from "./repositories/local-document.repository.js";
import {
  getArchiveJobCounts,
  listArchiveJobs,
  type ArchiveJobStatus,
} from "./db/archive-jobs.repository.js";
import type { DocumentChunkInput } from "./repositories/local-document.repository.js";

export const app = express();
app.use(cors());
app.use(express.json());

const aiClient = new AIServiceClient(env.aiServiceUrl);
const FALLBACK_DOCUMENT_MIME_TYPES: Record<string, string> = {
  txt: "text/plain",
  md: "text/markdown",
  markdown: "text/markdown",
  csv: "text/csv",
  json: "application/json",
  xml: "application/xml",
  yaml: "application/yaml",
  yml: "application/yaml",
  toml: "application/toml",
  ts: "text/typescript",
  tsx: "text/typescript",
  js: "text/javascript",
  jsx: "text/javascript",
  py: "text/x-python",
  sql: "application/sql",
  css: "text/css",
  html: "text/html",
  log: "text/plain",
  rst: "text/plain",
};

function splitOversizedText(text: string, limit: number): string[] {
  const sentences = text.split(/(?<=[.!?])\s+/);
  const parts: string[] = [];
  let current = "";
  for (const sentence of sentences) {
    if (sentence.length > limit) {
      if (current) parts.push(current);
      current = "";
      let remainder = sentence;
      while (remainder.length > limit) {
        let boundary = remainder.lastIndexOf(" ", limit);
        if (boundary < Math.floor(limit * 0.6)) boundary = limit;
        parts.push(remainder.slice(0, boundary).trim());
        remainder = remainder.slice(boundary).trim();
      }
      current = remainder;
    } else if (current && current.length + sentence.length + 1 <= limit) {
      current += ` ${sentence}`;
    } else {
      if (current) parts.push(current);
      current = sentence;
    }
  }
  if (current) parts.push(current);
  return parts;
}

function chunkDocumentText(content: string, limit = 1600): string[] {
  const paragraphs = content.split(/\r?\n\s*\r?\n/).map((part) => part.trim()).filter(Boolean);
  const chunks: string[] = [];
  for (const paragraph of paragraphs) {
    if (paragraph.length > limit) {
      chunks.push(...splitOversizedText(paragraph, limit));
    } else {
      chunks.push(paragraph);
    }
  }
  return chunks;
}

async function embedDocumentChunks(chunks: string[]): Promise<DocumentChunkInput[]> {
  const result: DocumentChunkInput[] = chunks.map((text) => ({ text, embedding: null }));
  for (let offset = 0; offset < chunks.length; offset += 40) {
    try {
      const embeddings = await aiClient.embedTexts(chunks.slice(offset, offset + 40));
      embeddings.forEach((embedding, index) => {
        result[offset + index].embedding = embedding;
      });
    } catch (error) {
      console.warn("Could not embed local document chunks; keyword retrieval remains available:", error);
      break;
    }
  }
  return result;
}

app.get("/", (req, res) => {
  res.send("Hii I am Root route");
});


app.use("/api/chats", chatRoutes);
app.use("/api", modelsRoutes);



app.get("/api/health", async (_req, res) => {
  const persisted = getPersistedModelSettings();
  try {
    const health = await aiClient.healthCheck();
    res.json({
      ok: health.ok ?? true,
      status: health.status ?? "healthy",
      service: health.service ?? "ai-service",
      ollama: health.ollama ?? { available: false },
      model: health.model ?? persisted.model,
      num_ctx: health.num_ctx ?? persisted.numCtx,
      configured_model_installed: health.configured_model_installed ?? null,
      active_generations: health.active_generations ?? 0,
      persisted_selection: persisted,
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : "AI service unavailable";
    res.status(503).json({
      ok: false,
      error: "AI service unavailable",
      details: message,
      persisted_selection: persisted,
    });
  }
});


app.post(
  "/api/documents/upload",
  multer({ storage: multer.memoryStorage(), limits: { fileSize: 5 * 1024 * 1024 } }).single("file"),
  async (req, res, next) => {
    try {
      const file = req.file;
      if (!file) {
        return res.status(400).json({ error: "file is required" });
      }
      const extension = file.originalname.toLowerCase().split(".").pop() || "";
      const mimeType = file.mimetype === "application/octet-stream"
        ? FALLBACK_DOCUMENT_MIME_TYPES[extension] || file.mimetype
        : file.mimetype || FALLBACK_DOCUMENT_MIME_TYPES[extension] || "text/plain";
      const supportedExtensions = new Set([
        "txt", "md", "markdown", "csv", "json", "xml", "yaml", "yml", "toml",
        "ts", "tsx", "js", "jsx", "py", "sql", "css", "html", "log", "rst",
      ]);
      if (!file.mimetype.startsWith("text/")
        && !["json", "xml", "yaml", "x-yaml", "javascript"].some((type) =>
          file.mimetype.includes(type))
        && !supportedExtensions.has(extension)) {
        return res.status(415).json({ error: "Only UTF-8 text-based documents are supported" });
      }

      let content: string;
      try {
        content = new TextDecoder("utf-8", { fatal: true }).decode(file.buffer);
      } catch {
        return res.status(400).json({ error: "Document must contain valid UTF-8 text" });
      }
      const textChunks = chunkDocumentText(content);
      if (!textChunks.length) {
        return res.status(400).json({ error: "Document contains no searchable text" });
      }
      const chunks = await embedDocumentChunks(textChunks);
      const result = createLocalDocument(
        file.originalname,
        mimeType,
        chunks,
        file.size,
        typeof req.body?.conversationId === "string" ? req.body.conversationId : undefined,
      );
      res.status(201).json(result);
    } catch (error) {
      next(error);
    }
  }
);

app.get("/api/documents", (_req, res) => {
  res.json(listLocalDocuments());
});

app.get("/api/documents/:id", (req, res) => {
  const document = getLocalDocument(req.params.id);
  if (!document) return res.status(404).json({ error: "document not found" });
  res.json(document);
});

app.delete("/api/documents/:id", (req, res) => {
  if (!deleteLocalDocument(req.params.id)) {
    return res.status(404).json({ error: "document not found" });
  }
  res.status(204).end();
});

app.post("/api/documents/search", async (req, res, next) => {
  try {
    const { query = "", limit = 5 } = req.body || {};
    if (typeof query !== "string" || !query.trim()) {
      return res.status(400).json({ error: "query is required" });
    }
    const resultLimit = Number(limit);
    if (!Number.isInteger(resultLimit) || resultLimit < 1 || resultLimit > 20) {
      return res.status(400).json({ error: "limit must be an integer between 1 and 20" });
    }
    let queryEmbedding: number[] | undefined;
    if (getDocumentEmbeddingCount() > 0) {
      try {
        [queryEmbedding] = await aiClient.embedTexts([query]);
      } catch (error) {
        console.warn("Local document embedding unavailable; using keyword retrieval:", error);
      }
    }
    const results = searchLocalDocuments(
      query,
      resultLimit,
      queryEmbedding,
      typeof req.body?.conversationId === "string" ? req.body.conversationId : undefined,
    );
    res.json(results);
  } catch (error) {
    next(error);
  }
});

app.get("/api/profile", (_req, res) => {
  res.json({ entries: listUserProfile() });
});

app.post("/api/profile", (req, res) => {
  const { category, key, value, confidence, evidence } = req.body || {};
  if (
    typeof category !== "string" || typeof key !== "string" || typeof value !== "string"
    || (confidence !== undefined && typeof confidence !== "number")
    || (evidence !== undefined && typeof evidence !== "string")
  ) {
    return res.status(400).json({ error: "category, key, and value are required" });
  }
  try {
    res.status(201).json(updateUserProfileEntry({ category, key, value, confidence, evidence }));
  } catch (error) {
    res.status(400).json({ error: error instanceof Error ? error.message : "Invalid profile entry" });
  }
});

app.patch("/api/profile/:id", (req, res) => {
  const current = listUserProfile().find((item) => item.id === req.params.id);
  if (!current) return res.status(404).json({ error: "profile entry not found" });
  const { value, evidence } = req.body || {};
  if (typeof value !== "string" || !value.trim() || (evidence !== undefined && typeof evidence !== "string")) {
    return res.status(400).json({ error: "value is required" });
  }
  try {
    res.json(updateUserProfileEntry({
      category: current.category,
      key: current.key,
      value,
      confidence: 1,
      evidence: typeof evidence === "string" ? evidence : "User correction",
    }));
  } catch (error) {
    res.status(400).json({ error: error instanceof Error ? error.message : "Invalid profile entry" });
  }
});

app.delete("/api/profile/:id", (req, res) => {
  if (!supersedeUserProfileEntry(req.params.id)) {
    return res.status(404).json({ error: "profile entry not found" });
  }
  res.status(204).end();
});

app.get("/api/conversations/:id", (req, res) => {
  if (!getChat(req.params.id)) return res.status(404).json({ error: "chat not found" });
  res.json({ conversationId: req.params.id, entries: getConversationArchive(req.params.id) });
});

app.post("/api/memory/search", async (req, res, next) => {
  const { query, conversationId, topic } = req.body || {};
  if ((typeof query !== "string" || !query.trim()) && typeof conversationId !== "string") {
    return res.status(400).json({ error: "query or conversationId is required" });
  }
  if (topic !== undefined && typeof topic !== "string") {
    return res.status(400).json({ error: "topic must be a string" });
  }
  try {
    if (typeof query !== "string" || !query.trim()) {
      return res.json({ conversationId, entries: getConversationArchive(conversationId) });
    }
    let queryEmbedding: number[] | undefined;
    if (getMemoryCounts().embeddedIndexRecords > 0) {
      try {
        [queryEmbedding] = await aiClient.embedTexts([query]);
      } catch (error) {
        console.warn("Local memory embedding unavailable; using keyword retrieval:", error);
      }
    }
    const startedAt = performance.now();
    const entries = retrieveConversationMemories(query, 5, queryEmbedding, {
      conversationId: typeof conversationId === "string" ? conversationId : undefined,
      topic,
    });
    console.info("memory retrieval", {
      elapsedMs: Math.round(performance.now() - startedAt),
      resultCount: entries.length,
      semanticQuery: Boolean(queryEmbedding),
    });
    res.json({
      conversationId: typeof conversationId === "string" ? conversationId : null,
      entries,
    });
  } catch (error) {
    next(error);
  }
});

app.get("/api/memory/stats", (_req, res) => {
  res.json({
    ...getMemoryCounts(),
    ...getDocumentCounts(),
    archiveJobs: getArchiveJobCounts(),
  });
});

app.get("/api/memory/archive-jobs", (req, res) => {
  const rawStatus = req.query.status;
  const allowedStatuses = new Set<ArchiveJobStatus>(["pending", "succeeded", "failed", "exhausted"]);
  if (rawStatus !== undefined) {
    if (typeof rawStatus !== "string" || !allowedStatuses.has(rawStatus as ArchiveJobStatus)) {
      return res.status(400).json({ error: "status must be pending, succeeded, failed, or exhausted" });
    }
    return res.json({ jobs: listArchiveJobs(rawStatus as ArchiveJobStatus) });
  }
  res.json({ jobs: listArchiveJobs() });
});

app.post("/api/tools/execute", async (req, res, next) => {
  try {
    const { name, input = {} } = req.body || {};
    if (!name) {
      return res.status(400).json({ error: "tool name is required" });
    }

    const result = await aiClient.executeTool(String(name), input || {});
    res.json(result);
  } catch (error) {
    next(error);
  }
});

app.use((err: Error, _req: express.Request, res: express.Response, _next: express.NextFunction) => {
  if (err instanceof multer.MulterError) {
    const tooLarge = err.code === "LIMIT_FILE_SIZE";
    return res.status(tooLarge ? 413 : 400).json({
      error: tooLarge ? "document exceeds the 5 MiB upload limit" : err.message,
    });
  }
  res.status(500).json({
    error: err.message || "Internal error",
    hint: "Ensure the Python AI service is running with `npm run ai` or the `AI_SERVICE_URL` is correct."
  });
});
