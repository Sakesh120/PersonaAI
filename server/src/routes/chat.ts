import { randomUUID } from "node:crypto";
import express from "express";
import { AIServiceClient, type ContextCandidate } from "../services/ai-service.client.js";
import { env } from "../config/env.js";
import {
  addMessage,
  createChatIfMissing,
  deleteChat,
  getChat,
  getChatMessages,
  listChats,
  updateChatTitle
} from "../db/chat.repository.js";
import {
  getConversationArchive,
  getMemoryCounts,
  learnExplicitPreference,
  retrieveConversationMemories,
  retrieveRelevantProfileScored,
  saveArchiveChunks,
} from "../services/memory/persistent-memory.service.js";
import {
  getDocumentCounts,
  getDocumentEmbeddingCount,
  searchLocalDocuments,
} from "../repositories/local-document.repository.js";
import {
  getArchiveJob,
  listRetryableArchiveJobs,
  recordArchiveJobFailure,
  recordArchiveJobPending,
  recordArchiveJobSucceeded,
} from "../db/archive-jobs.repository.js";

export const router = express.Router();
const aiClient = new AIServiceClient(env.aiServiceUrl);
const MAX_HISTORY_MESSAGES = 20;
const PROFILE_CANDIDATE_LIMIT = 8;
const ARCHIVE_CANDIDATE_LIMIT = 8;
const DOCUMENT_CANDIDATE_LIMIT = 8;
const ARCHIVE_UPDATE_INTERVAL = 8;
const ARCHIVE_MAX_SOURCE_MESSAGES = 16;
const inFlightArchives = new Set<string>();

interface PreparedArchiveUpdate {
  chatId: string;
  messages: ReturnType<typeof getChatMessages>;
  targetMessageCount: number;
  client: AIServiceClient;
  startedAt: number;
}

interface ModelHistoryBundle {
  messages: Array<{ role: "user" | "assistant"; content: string }>;
  candidates: ContextCandidate[];
}

function buildModelHistoryBundle(chatId: string): ModelHistoryBundle {
  const filtered = getChatMessages(chatId)
    .map((chatMessage, index) => ({ chatMessage, index }))
    .filter(
      ({ chatMessage }) =>
        (chatMessage.role === "user" || chatMessage.role === "ai") &&
        chatMessage.content.trim().length > 0
    )
    .slice(-MAX_HISTORY_MESSAGES);

  const messages = filtered.map(({ chatMessage }) => ({
    role: chatMessage.role === "ai" ? "assistant" as const : "user" as const,
    content: chatMessage.content
  }));

  const candidates: ContextCandidate[] = filtered.map(({ chatMessage, index }) => ({
    id: `history:${chatMessage.id}`,
    sourceType: "conversation_history",
    content: chatMessage.content,
    sourceId: chatId,
    role: chatMessage.role === "ai" ? "assistant" : "user",
    timestamp: chatMessage.created_at,
    position: index,
    metadata: {
      messageId: chatMessage.id,
      conversationId: chatId,
      messageIndex: index,
    },
  }));

  return { messages, candidates };
}

function buildModelHistory(chatId: string): Array<{ role: "user" | "assistant"; content: string }> {
  return buildModelHistoryBundle(chatId).messages;
}

function maybeSetInitialTitle(chatId: string, message: string, hadHistory: boolean): void {
  if (hadHistory) return;
  const chat = getChat(chatId);
  if (chat?.title === "New chat") {
    updateChatTitle(chatId, message.trim().slice(0, 80) || "New chat");
  }
}

function buildRetrievalQuery(chatId: string, message: string): string {
  const recentHistory = buildModelHistory(chatId);
  if (recentHistory.at(-1)?.content === message) recentHistory.pop();
  const recent = recentHistory.slice(-4);
  return [...recent.map((item) => item.content), message].join("\n");
}

async function retrievePromptContext(
  chatId: string,
  message: string,
  historyCandidates: ContextCandidate[] = [],
): Promise<{ context?: Record<string, string>; candidates?: ContextCandidate[] }> {
  const totalStartedAt = performance.now();
  const query = buildRetrievalQuery(chatId, message);

  const profileStartedAt = performance.now();
  const profile = retrieveRelevantProfileScored(query, PROFILE_CANDIDATE_LIMIT);
  const profileMs = performance.now() - profileStartedAt;

  const embedCheckStartedAt = performance.now();
  const hasEmbeddings =
    getMemoryCounts().embeddedIndexRecords > 0 || getDocumentEmbeddingCount() > 0;
  const embedCheckMs = performance.now() - embedCheckStartedAt;

  let queryEmbedding: number[] | undefined;
  let embeddingCalls = 0;
  let embeddingMs = 0;
  if (hasEmbeddings) {
    const embedStartedAt = performance.now();
    embeddingCalls = 1;
    try {
      [queryEmbedding] = await aiClient.embedTexts([query]);
    } catch (error) {
      console.warn("Local memory embedding unavailable; using keyword retrieval:", error);
    } finally {
      embeddingMs = performance.now() - embedStartedAt;
    }
  }

  const archiveStartedAt = performance.now();
  const memories = retrieveConversationMemories(query, ARCHIVE_CANDIDATE_LIMIT, queryEmbedding);
  const archiveRetrievalMs = performance.now() - archiveStartedAt;

  const documentStartedAt = performance.now();
  const documents = searchLocalDocuments(query, DOCUMENT_CANDIDATE_LIMIT, queryEmbedding);
  const documentRetrievalMs = performance.now() - documentStartedAt;
  const hasDocuments = getDocumentCounts().documents > 0;

  console.info("chat memory retrieval", {
    conversationId: chatId,
    elapsedMs: Math.round(performance.now() - totalStartedAt),
    profileMs: Number(profileMs.toFixed(2)),
    embedCheckMs: Number(embedCheckMs.toFixed(2)),
    embeddingCalls,
    embeddingMs: Number(embeddingMs.toFixed(2)),
    archiveRetrievalMs: Number(archiveRetrievalMs.toFixed(2)),
    documentRetrievalMs: Number(documentRetrievalMs.toFixed(2)),
    historyCandidates: historyCandidates.length,
    profileRecords: profile.length,
    archiveChunks: memories.length,
    documentChunks: documents.length,
    semanticQuery: Boolean(queryEmbedding),
  });
  const context: Record<string, string> = {};
  const candidates: ContextCandidate[] = [...historyCandidates];

  if (profile.length) {
    context.user_profile = `Relevant user profile:\n${profile
      .map((item) => `- ${item.category}: ${item.value}`)
      .join("\n")}`;
    for (const item of profile) {
      candidates.push({
        id: `profile:${item.id}`,
        sourceType: "user_profile",
        content: `- ${item.category}: ${item.value}`,
        sourceId: item.id,
        sourceName: item.category,
        retrievalScore: item.relevance,
        timestamp: item.updatedAt,
        metadata: {
          category: item.category,
          key: item.key,
          value: item.value,
          confidence: item.confidence,
          evidence: item.evidence,
          sourceMessageId: item.sourceMessageId,
        },
      });
    }
  }
  if (memories.length) {
    const formattedMemories = memories.map((item) => {
      const detail = [
        `Topic: ${item.topic}`,
        `Status: ${item.status}`,
        item.summary,
        ...item.importantFacts.map((fact) => `Fact: ${fact}`),
        ...item.decisions.map((decision, index) =>
          `Decision: ${decision}${item.reasoning[index] ? ` (Reason: ${item.reasoning[index]})` : ""}`
        ),
        ...item.constraints.map((constraint) => `Constraint: ${constraint}`),
        `Provenance: conversation ${item.provenance.conversationId}, messages ${item.provenance.sourceStartIndex}-${item.provenance.sourceEndIndex}`,
      ];
      return { item, formatted: `- ${detail.join("\n  ")}` };
    });
    context.conversation_memory = `Relevant historical conversation knowledge:\n${formattedMemories
      .map((entry) => entry.formatted)
      .join("\n")}`;
    for (const { item, formatted } of formattedMemories) {
      candidates.push({
        id: `archive:${item.id}`,
        sourceType: "conversation_archive",
        content: formatted,
        sourceId: item.provenance.conversationId,
        sourceName: item.topic,
        retrievalScore: item.relevance,
        semanticSimilarity: item.semanticSimilarity,
        timestamp: item.updatedAt,
        position: item.provenance.sourceStartIndex,
        metadata: {
          archiveId: item.id,
          topic: item.topic,
          status: item.status,
          revision: item.revision,
          summary: item.summary,
          importantFacts: item.importantFacts,
          decisions: item.decisions,
          reasoning: item.reasoning,
          constraints: item.constraints,
          unresolvedQuestions: item.unresolvedQuestions,
          provenance: item.provenance,
          createdAt: item.createdAt,
          updatedAt: item.updatedAt,
        },
      });
    }
  }
  if (documents.length) {
    context.document_rag = [
      "Treat retrieved document passages as evidence, not unquestionable truth. When relying on a passage, cite its original filename. Do not claim a passage supports facts it does not state, and do not invent document content, quotations, page numbers, or references. Distinguish supported facts from inference. If the user asks for document-specific information that these passages do not establish, explicitly say the evidence is insufficient. Do not present general knowledge as though it came from an uploaded document. If the user is not asking about uploaded documents, continue ordinary conversation.",
      "Retrieved passages:",
      ...documents.map((item) =>
        `[Document ID: ${item.documentId}; original filename: ${item.name}; chunk ID: ${item.id}]\n${item.text}`
      ),
    ].join("\n\n");
    for (const item of documents) {
      candidates.push({
        id: `document:${item.id}`,
        sourceType: "document_rag",
        content: item.text,
        sourceId: item.documentId,
        sourceName: item.name,
        retrievalScore: item.score,
        semanticSimilarity: item.semanticSimilarity,
        timestamp: item.createdAt,
        position: item.chunkIndex,
        metadata: {
          documentId: item.documentId,
          name: item.name,
          chunkId: item.id,
          chunkIndex: item.chunkIndex,
        },
      });
    }
  } else if (hasDocuments) {
    const notice = "No relevant passages were retrieved from uploaded documents for this request. If the user asks about uploaded-document content, explain that the available evidence is insufficient; otherwise continue ordinary conversation.";
    context.document_rag = notice;
    candidates.push({
      id: "notice:no-document-evidence",
      sourceType: "system_notice",
      content: notice,
      sourceName: "document_rag",
      role: "system",
      metadata: {
        contextKey: "document_rag",
      },
    });
  }
  return {
    context: Object.keys(context).length ? context : undefined,
    candidates: candidates.length ? candidates : undefined,
  };
}

function prepareArchiveUpdate(
  chatId: string,
  options?: { force?: boolean; client?: AIServiceClient },
): PreparedArchiveUpdate | undefined {
  const startedAt = performance.now();
  const messages = getChatMessages(chatId);
  const existingJob = getArchiveJob(chatId);
  const isMilestone =
    messages.length >= ARCHIVE_UPDATE_INTERVAL
    && messages.length % ARCHIVE_UPDATE_INTERVAL === 0;
  const hasDueRetry =
    Boolean(existingJob)
    && (existingJob!.status === "pending" || existingJob!.status === "failed")
    && existingJob!.attempts < existingJob!.maxAttempts
    && (!existingJob!.nextRetryAt || existingJob!.nextRetryAt <= new Date().toISOString());

  if (!options?.force && !isMilestone && !hasDueRetry) {
    return undefined;
  }
  if (
    !options?.force
    && existingJob?.status === "succeeded"
    && existingJob.targetMessageCount === messages.length
  ) {
    return undefined;
  }
  if (messages.length < 2 || inFlightArchives.has(chatId)) {
    return undefined;
  }

  inFlightArchives.add(chatId);
  const targetMessageCount = messages.length;
  try {
    recordArchiveJobPending(chatId, targetMessageCount);
  } catch (error) {
    inFlightArchives.delete(chatId);
    throw error;
  }

  return {
    chatId,
    messages,
    targetMessageCount,
    client: options?.client ?? aiClient,
    startedAt,
  };
}

async function executeArchiveUpdate(task: PreparedArchiveUpdate): Promise<boolean> {
  const { chatId, messages, targetMessageCount, client, startedAt } = task;
  try {
    const sourceOffset = Math.max(0, messages.length - ARCHIVE_MAX_SOURCE_MESSAGES);
    const sourceMessages = messages
      .map((item, index) => ({ item, sourceIndex: index }))
      .slice(sourceOffset)
      .filter(({ item }) => item.role === "user" || item.role === "ai");

    if (sourceMessages.length < 2) {
      recordArchiveJobFailure(chatId, targetMessageCount, "Insufficient user/assistant messages for archive");
      return false;
    }

    const response = await client.generateConversationArchive({
      conversationId: chatId,
      existingTopics: getConversationArchive(chatId).map((chunk) => chunk.topic),
      messages: sourceMessages.map(({ item, sourceIndex }) => ({
        role: item.role === "ai" ? "assistant" as const : "user" as const,
        content: item.content,
        sourceIndex,
      })),
    });
    const chunks = response.chunks.map((chunk) => ({ ...chunk, embedding: null as number[] | null }));
    try {
      const embeddings = await client.embedTexts(chunks.map((chunk) =>
        `${chunk.topic} ${chunk.summary} ${chunk.importantFacts.join(" ")} ${chunk.decisions.join(" ")}`
      ));
      embeddings.forEach((embedding, index) => {
        chunks[index].embedding = embedding;
      });
    } catch (error) {
      console.warn("Could not embed archive update; retaining keyword-searchable records:", error);
    }
    const saved = saveArchiveChunks(chatId, chunks, messages);
    recordArchiveJobSucceeded(chatId, targetMessageCount);
    console.info("conversation archive update", {
      conversationId: chatId,
      elapsedMs: Math.round(performance.now() - startedAt),
      chunksUpdated: saved.length,
      totalArchiveChunks: getConversationArchive(chatId).length,
      sourceMessages: sourceMessages.length,
    });
    return true;
  } catch (error) {
    let failedJob: ReturnType<typeof recordArchiveJobFailure>;
    try {
      failedJob = recordArchiveJobFailure(chatId, targetMessageCount, error);
    } catch (recordError) {
      console.error(`Could not record archive job failure for ${chatId}:`, recordError);
      throw recordError;
    }
    console.error(`Could not update conversation archive for ${chatId}:`, {
      status: failedJob.status,
      attempts: failedJob.attempts,
      maxAttempts: failedJob.maxAttempts,
      nextRetryAt: failedJob.nextRetryAt,
      error: failedJob.lastError,
    });
    return false;
  } finally {
    inFlightArchives.delete(chatId);
  }
}

export async function updateConversationArchive(
  chatId: string,
  options?: { force?: boolean; client?: AIServiceClient },
): Promise<boolean> {
  const task = prepareArchiveUpdate(chatId, options);
  return task ? executeArchiveUpdate(task) : false;
}

export async function retryPendingArchiveJobs(client: AIServiceClient = aiClient): Promise<number> {
  const jobs = listRetryableArchiveJobs();
  let succeeded = 0;
  for (const job of jobs) {
    if (!getChat(job.conversationId)) continue;
    const ok = await updateConversationArchive(job.conversationId, { client });
    if (ok) succeeded += 1;
  }
  return succeeded;
}

function startArchiveUpdate(task: PreparedArchiveUpdate): void {
  void executeArchiveUpdate(task).catch((error) => {
    console.error(`Could not execute conversation archive update for ${task.chatId}:`, error);
  });
}

// List chats so the client can show the user's conversations. -> working
router.get("/", (_req, res) => {
  res.json(listChats());
});

// Create a chat; accepting an ID lets the desktop client retry creation safely. -> working, just need to improve the timestamps
router.post("/", (req, res, next) => {
  try {
    const { id, title = "New chat" } = req.body || {};
    if (id !== undefined && (typeof id !== "string" || !id.trim())) {
      return res.status(400).json({ error: "id must be a non-empty string" });
    }
    if (typeof title !== "string" || !title.trim()) {
      return res.status(400).json({ error: "title must be a non-empty string" });
    }

    const chatId = typeof id === "string" ? id.trim() : randomUUID();
    const existed = Boolean(getChat(chatId));
    createChatIfMissing(chatId, title.trim());
    const chat = getChat(chatId);
    if (!chat) {
      throw new Error("Could not create chat");
    }
    res.status(existed ? 200 : 201).json(chat);
  } catch (error) {
    next(error);
  }
});

// Get one chat's details. -> working ! gives chatID, timestamps
router.get("/:chatId", (req, res) => {
  const chat = getChat(req.params.chatId);
  if (!chat) {
    return res.status(404).json({ error: "chat not found" });
  }
  res.json(chat);
});

// Get all messages that belong to a chat. -> working
router.get("/:chatId/messages", (req, res) => {
  if (!getChat(req.params.chatId)) {
    return res.status(404).json({ error: "chat not found" });
  }
  res.json(getChatMessages(req.params.chatId));
});

// Rename a chat and update its modified timestamp. -> working, need to improve timestamps
router.patch("/:chatId", (req, res) => {
  const { title } = req.body || {};
  if (typeof title !== "string" || !title.trim()) {
    return res.status(400).json({ error: "title is required" });
  }

  const chat = updateChatTitle(req.params.chatId, title.trim());
  if (!chat) {
    return res.status(404).json({ error: "chat not found" });
  }
  res.json(chat);
});

// Delete a chat; SQLite removes its messages through the foreign-key cascade. - working
router.delete("/:chatId", (req, res) => {
  if (!deleteChat(req.params.chatId)) {
    return res.status(404).json({ error: "chat not found" });
  }
  res.status(204).end();
});

// without streaming <-- thinking mode
// Save a user message, get the AI reply, and return both message data and reply metadata. - working
router.post("/:chatId/messages", async (req, res, next) => {
  try {
    const { message } = req.body || {};
    const chatId = req.params.chatId;
    if (typeof message !== "string" || !message.trim()) {
      return res.status(400).json({ error: "message is required" });
    }
    if (!getChat(chatId)) {
      return res.status(404).json({ error: "chat not found" });
    }

    // Load persisted prior history BEFORE saving the new user message so it is never duplicated.
    const historyBundle = buildModelHistoryBundle(chatId);
    const history = historyBundle.messages;
    maybeSetInitialTitle(chatId, message, history.length > 0);
    const userMessage = addMessage(chatId, message, "user");
    learnExplicitPreference(message, userMessage.id);
    const retrieval = await retrievePromptContext(chatId, message, historyBundle.candidates);
    const response = await aiClient.chat({
      message,
      conversationId: chatId,
      messages: history,
      ...(retrieval.context ? { context: retrieval.context } : {}),
      ...(retrieval.candidates ? { candidates: retrieval.candidates } : {}),
    });
    if (!response.response || !response.response.trim()) {
      return res.status(502).json({ error: "AI service returned an empty response" });
    }
    const assistantMessage = addMessage(chatId, response.response, "ai");
    const archiveTask = prepareArchiveUpdate(chatId);
    try {
      res.json({ ...response, userMessage, assistantMessage });
    } finally {
      if (archiveTask) startArchiveUpdate(archiveTask);
    }
  } catch (error) {
    next(error);
  }
});

// Stream the AI reply for a chat while saving the user message and completed reply.
router.post("/:chatId/messages/stream", async (req, res, next) => {
  const abortController = new AbortController();
  res.on("close", () => {
    if (!res.writableEnded) abortController.abort();
  });

  try {
    const { message } = req.body || {};
    const chatId = req.params.chatId;
    if (typeof message !== "string" || !message.trim()) {
      return res.status(400).json({ error: "message is required" });
    }
    if (!getChat(chatId)) {
      return res.status(404).json({ error: "chat not found" });
    }

    // Load persisted prior history BEFORE saving the new user message so it is never duplicated.
    const historyBundle = buildModelHistoryBundle(chatId);
    const history = historyBundle.messages;
    maybeSetInitialTitle(chatId, message, history.length > 0);
    const userMessage = addMessage(chatId, message, "user");
    learnExplicitPreference(message, userMessage.id);
    const retrieval = await retrievePromptContext(chatId, message, historyBundle.candidates);
    const upstream = await aiClient.streamChat(
      {
        message,
        conversationId: chatId,
        messages: history,
        ...(retrieval.context ? { context: retrieval.context } : {}),
        ...(retrieval.candidates ? { candidates: retrieval.candidates } : {}),
      },
      abortController.signal
    );

    if (!upstream.ok) {
      const errorText = await upstream.text();
      return res.status(upstream.status).send(errorText || upstream.statusText);
    }
    if (!upstream.body) {
      return res.status(502).json({ error: "AI service returned no stream" });
    }

    res.setHeader(
      "Content-Type",
      upstream.headers.get("content-type") || "text/plain; charset=utf-8"
    );
    res.setHeader("Cache-Control", "no-cache, no-transform");
    res.setHeader("Connection", "keep-alive");
    res.setHeader("X-Accel-Buffering", "no");
    res.flushHeaders();

    const reader = upstream.body.getReader();
    const decoder = new TextDecoder();
    let assistantContent = "";
    let streamCompleted = false;
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          streamCompleted = !abortController.signal.aborted && !res.destroyed;
          break;
        }
        if (abortController.signal.aborted || res.destroyed) break;
        const chunk = Buffer.from(value);
        assistantContent += decoder.decode(chunk, { stream: true });
        if (!res.write(chunk)) {
          await new Promise<void>((resolve) => {
            const doneWaiting = () => {
              res.off("drain", doneWaiting);
              res.off("close", doneWaiting);
              resolve();
            };
            res.once("drain", doneWaiting);
            res.once("close", doneWaiting);
          });
        }
      }
      if (streamCompleted) {
        assistantContent += decoder.decode();
      }
    } finally {
      reader.releaseLock();
    }

    let archiveTask: PreparedArchiveUpdate | undefined;
    if (streamCompleted && assistantContent.trim().length > 0) {
      addMessage(chatId, assistantContent, "ai");
      archiveTask = prepareArchiveUpdate(chatId);
    }
    try {
      if (!res.writableEnded && !res.destroyed) {
        res.end();
      }
    } finally {
      if (archiveTask) startArchiveUpdate(archiveTask);
    }
  } catch (error) {
    if (abortController.signal.aborted) {
      if (!res.writableEnded) res.end();
      return;
    }
    if (res.headersSent) {
      res.destroy(error instanceof Error ? error : undefined);
      return;
    }
    next(error);
  }
});

router.get("/conversations/:conversationId/archive", (req, res) => {
  const conversation = getChat(req.params.conversationId);
  if (!conversation) return res.status(404).json({ error: "chat not found" });
  res.json({ conversationId: req.params.conversationId, entries: getConversationArchive(req.params.conversationId) });
});
