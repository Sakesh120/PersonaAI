import { mkdtempSync, rmSync } from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";

interface RecordedRequest {
  path: string;
  body: {
    message?: string;
    conversationId?: string;
    context?: Record<string, string>;
    texts?: string[];
    messages?: Array<{ role: string; content: string; sourceIndex?: number }>;
    candidates?: Array<{
      id: string;
      sourceType: string;
      content: string;
      sourceId?: string;
      sourceName?: string;
      retrievalScore?: number;
      semanticSimilarity?: number;
      role?: string;
      timestamp?: string;
      position?: number;
      metadata?: Record<string, unknown>;
    }>;
  };
}

let tempDir = "";
let mockAiServer: http.Server;
let mockAiUrl = "";
let apiServer: http.Server;
let apiUrl = "";
let recordedRequests: RecordedRequest[] = [];
let mockMode: "ok" | "empty" | "abort-mid-stream" | "error-502" | "delayed-archive" | "archive-error" = "ok";
let archiveGate: Promise<void> | undefined;
let releaseArchiveGate: (() => void) | undefined;
let archiveJobStatusAtStreamEnd: string | undefined;

async function listen(server: http.Server): Promise<string> {
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") {
    throw new Error("Could not bind test server");
  }
  return `http://127.0.0.1:${address.port}`;
}

async function close(server: http.Server | undefined): Promise<void> {
  if (!server) return;
  await new Promise<void>((resolve, reject) =>
    server.close((error) => (error ? reject(error) : resolve()))
  );
}

describe("chat continuity API", () => {
  let database: typeof import("../db/database.js")["database"];

  beforeAll(async () => {
    tempDir = mkdtempSync(path.join(os.tmpdir(), "personaai-chat-test-"));

    mockAiServer = http.createServer(async (req, res) => {
      const chunks: Buffer[] = [];
      for await (const chunk of req) {
        chunks.push(Buffer.from(chunk));
      }
      const raw = Buffer.concat(chunks).toString("utf8");
      const body = raw ? JSON.parse(raw) : {};
      recordedRequests.push({ path: req.url || "", body });

      if (mockMode === "error-502") {
        res.statusCode = 502;
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({ detail: "mock ollama failure" }));
        return;
      }

      if (req.url === "/api/memory/archive") {
        if (mockMode === "archive-error") {
          res.statusCode = 502;
          res.setHeader("Content-Type", "application/json");
          res.end(JSON.stringify({ detail: "mock archive failure" }));
          return;
        }
        if (mockMode === "delayed-archive" && archiveGate) {
          await archiveGate;
        }
        const messages = body.messages || [];
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({
          conversationId: body.conversationId,
          chunks: [{
            topic: "Sample discussion",
            summary: "The conversation covered a durable sample topic.",
            importantFacts: ["The sample archive is persisted."],
            decisions: ["Keep the generated archive."],
            reasoning: ["It supports later selective retrieval."],
            constraints: [],
            unresolvedQuestions: [],
            sourceStartIndex: messages[0]?.sourceIndex ?? 0,
            sourceEndIndex: messages[messages.length - 1]?.sourceIndex ?? 0,
            status: "current",
          }],
        }));
        return;
      }

      if (req.url === "/api/memory/embed") {
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify({
          embeddings: (body.texts || []).map(() => [1, 0]),
        }));
        return;
      }

      if (req.url === "/api/chat") {
        res.statusCode = 200;
        res.setHeader("Content-Type", "application/json");
        res.end(
          JSON.stringify({
            response: mockMode === "empty" ? "   " : "non-stream reply",
            conversationId: body.conversationId || "default",
            model: "qwen3.5:9b",
          })
        );
        return;
      }

      if (req.url === "/api/chat/stream") {
        res.statusCode = 200;
        res.setHeader("Content-Type", "text/plain; charset=utf-8");
        res.flushHeaders();

        if (mockMode === "empty") {
          res.end();
          return;
        }

        if (mockMode === "abort-mid-stream") {
          res.write("partial ");
          await new Promise((resolve) => setTimeout(resolve, 40));
          res.destroy();
          return;
        }

        res.write("Hello ");
        await new Promise((resolve) => setTimeout(resolve, 20));
        res.end("world!");
        return;
      }

      res.statusCode = 404;
      res.end("not found");
    });

    mockAiUrl = await listen(mockAiServer);
    process.env.DATA_DIR = tempDir;
    process.env.AI_SERVICE_URL = mockAiUrl;

    const dbModule = await import("../db/database.js");
    database = dbModule.database;
    const { app } = await import("../app.js");
    apiServer = http.createServer((req, res) => {
      if (req.url === "/api/chats/conv-async-archive/messages/stream") {
        const endResponse = res.end.bind(res);
        res.end = (() => {
          const job = database.prepare(
            "SELECT status FROM archive_jobs WHERE conversation_id = ?"
          ).get("conv-async-archive") as { status: string } | undefined;
          archiveJobStatusAtStreamEnd = job?.status;
          return endResponse();
        }) as typeof res.end;
      }
      app(req, res);
    });
    apiUrl = await listen(apiServer);
  });

  beforeEach(() => {
    recordedRequests = [];
    mockMode = "ok";
    archiveGate = undefined;
    releaseArchiveGate = undefined;
    archiveJobStatusAtStreamEnd = undefined;
    database.exec("DELETE FROM documents; DELETE FROM messages; DELETE FROM chats;");
  });

  afterAll(async () => {
    await close(apiServer);
    await close(mockAiServer);
    database?.close();
    if (tempDir) {
      rmSync(tempDir, { recursive: true, force: true });
    }
  });

  it("orders conversations by most recent activity with deterministic tie-breaking", async () => {
    const first = database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    );
    const sameTs = "2026-12-24T10:00:00.000Z";
    first.run("chat-a", "First", sameTs, sameTs);
    first.run("chat-b", "Second", sameTs, sameTs);
    first.run("chat-c", "Newest", "2026-12-24T11:00:00.000Z", "2026-12-24T11:00:00.000Z");

    const response = await fetch(`${apiUrl}/api/chats`);
    expect(response.status).toBe(200);
    const chats = (await response.json()) as Array<{ id: string }>;
    expect(chats.map((chat) => chat.id)).toEqual(["chat-c", "chat-b", "chat-a"]);
  });

  it("sends prior persisted history without duplicating the current user message and persists stream once", async () => {
    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-1", title: "New chat" }),
    });

    const firstRes = await fetch(`${apiUrl}/api/chats/conv-1/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "My favorite color is teal." }),
    });
    expect(firstRes.status).toBe(200);
    expect(await firstRes.text()).toBe("Hello world!");

    expect(recordedRequests).toHaveLength(1);
    expect(recordedRequests[0].body).toEqual({
      message: "My favorite color is teal.",
      conversationId: "conv-1",
      messages: [],
    });

    const secondRes = await fetch(`${apiUrl}/api/chats/conv-1/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "What is my favorite color?" }),
    });
    expect(secondRes.status).toBe(200);
    expect(await secondRes.text()).toBe("Hello world!");

    expect(recordedRequests).toHaveLength(2);
    expect(recordedRequests[1].body).toMatchObject({
      message: "What is my favorite color?",
      conversationId: "conv-1",
      messages: [
        { role: "user", content: "My favorite color is teal." },
        { role: "assistant", content: "Hello world!" },
      ],
    });
    expect(recordedRequests[1].body.candidates).toEqual([
      expect.objectContaining({
        sourceType: "conversation_history",
        role: "user",
        content: "My favorite color is teal.",
        position: 0,
        sourceId: "conv-1",
        timestamp: expect.any(String),
      }),
      expect.objectContaining({
        sourceType: "conversation_history",
        role: "assistant",
        content: "Hello world!",
        position: 1,
        sourceId: "conv-1",
        timestamp: expect.any(String),
      }),
    ]);

    const messagesRes = await fetch(`${apiUrl}/api/chats/conv-1/messages`);
    const messages = (await messagesRes.json()) as Array<{ role: string; content: string }>;
    expect(messages.map((m) => [m.role, m.content])).toEqual([
      ["user", "My favorite color is teal."],
      ["ai", "Hello world!"],
      ["user", "What is my favorite color?"],
      ["ai", "Hello world!"],
    ]);

    const chatRes = await fetch(`${apiUrl}/api/chats/conv-1`);
    const chat = (await chatRes.json()) as { title: string };
    expect(chat.title).toBe("My favorite color is teal.");
  });

  it("retrieves profile, conversation archive, and document knowledge independently for chat", async () => {
    const now = new Date().toISOString();
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("conv-sources", "Memory sources", now, now);
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    insertMessage.run("source-user", "I want to understand the React ecosystem.", "user", "conv-sources", now);
    insertMessage.run("source-ai", "The React ecosystem includes libraries and tooling.", "ai", "conv-sources", now);
    database.prepare(`
      INSERT INTO user_profile (
        id, category, profile_key, value, confidence, evidence, source_message_id,
        created_at, updated_at, superseded_at
      ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL)
    `).run("profile-react", "communication", "communication",
      "Prefers concise explanations of React topics.", 1, "Explicit preference", now, now);
    database.prepare(`
      INSERT INTO conversation_archive (
        id, conversation_id, topic, topic_key, summary, important_facts, decisions,
        reasoning, constraints, unresolved_questions, source_start_message_id,
        source_end_message_id, source_start_index, source_end_index, revision,
        created_at, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `).run("archive-react", "conv-sources", "React ecosystem", "react ecosystem",
      "The earlier discussion covered React libraries and ecosystem tradeoffs.",
      JSON.stringify(["React has a broad library ecosystem."]), JSON.stringify([]),
      JSON.stringify([]), JSON.stringify([]), JSON.stringify([]),
      "source-user", "source-ai", 0, 1, 1, now, now);
    database.prepare(`
      INSERT INTO memory_index (
        id, archive_chunk_id, conversation_id, topic, topic_key, description, keywords,
        status, embedding_json, created_at, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
    `).run("index-react", "archive-react", "conv-sources", "React ecosystem",
      "react ecosystem", "React framework libraries", JSON.stringify(["react", "ecosystem", "library"]),
      "current", now, now);
    database.prepare(`
      INSERT INTO documents (id, name, mime_type, created_at, updated_at)
      VALUES (?, ?, ?, ?, ?)
    `).run("doc-react", "react-guide.txt", "text/plain", now, now);
    database.prepare(`
      INSERT INTO document_chunks (id, document_id, chunk_index, text, embedding_json, created_at)
      VALUES (?, ?, ?, ?, NULL, ?)
    `).run("doc-chunk-react", "doc-react", 0,
      "React ecosystem guide with component libraries and developer tools.", now);

    const response = await fetch(`${apiUrl}/api/chats/conv-sources/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "How do you explain the React ecosystem?" }),
    });
    expect(response.status).toBe(200);
    expect(recordedRequests[0].body.context?.user_profile).toContain("Prefers concise");
    expect(recordedRequests[0].body.context?.conversation_memory).toContain("React libraries");
    expect(recordedRequests[0].body.context?.document_rag).toContain("component libraries");
    expect(recordedRequests[0].body.context?.document_rag).toContain("original filename: react-guide.txt");
    expect(recordedRequests[0].body.context?.document_rag).toContain("Document ID: doc-react");
    expect(recordedRequests[0].body.context?.document_rag).toContain("chunk ID: doc-chunk-react");
    expect(recordedRequests[0].body.context?.document_rag).toContain("evidence is insufficient");
    const sentCandidates = recordedRequests[0].body.candidates ?? [];
    expect(sentCandidates.some((c) => c.sourceType === "user_profile" && typeof c.retrievalScore === "number")).toBe(true);
    expect(sentCandidates.some((c) => c.sourceType === "conversation_archive" && c.sourceId === "conv-sources" && c.position === 0)).toBe(true);
    expect(sentCandidates.some((c) => c.sourceType === "document_rag" && c.sourceId === "doc-react" && c.sourceName === "react-guide.txt" && c.position === 0)).toBe(true);
  });

  it("retrieves Alyssa Grace evidence for an uncertain entity question and rejects unrelated evidence", async () => {
    const now = new Date().toISOString();
    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-alyssa", title: "Alyssa" }),
    });
    database.prepare(`
      INSERT INTO documents (id, name, mime_type, created_at, updated_at)
      VALUES (?, ?, ?, ?, ?)
    `).run("doc-alyssa", "alyssa-profile.txt", "text/plain", now, now);
    database.prepare(`
      INSERT INTO document_chunks (id, document_id, chunk_index, text, embedding_json, created_at)
      VALUES (?, ?, ?, ?, NULL, ?)
    `).run(
      "alyssa-chunk",
      "doc-alyssa",
      0,
      "Alyssa Grace is a product designer who led the 2019 community program.",
      now,
    );

    const response = await fetch(`${apiUrl}/api/chats/conv-alyssa/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Who is Alyssa Grace?" }),
    });
    expect(response.status).toBe(200);
    expect(recordedRequests[0].body.context?.document_rag).toContain("Alyssa Grace is a product designer");
    expect(recordedRequests[0].body.candidates?.some((candidate) =>
      candidate.sourceType === "document_rag"
      && candidate.sourceId === "doc-alyssa"
      && candidate.content.includes("Alyssa Grace")
    )).toBe(true);

    const unrelatedResponse = await fetch(`${apiUrl}/api/chats/conv-alyssa/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Who is Boris?" }),
    });
    expect(unrelatedResponse.status).toBe(200);
    expect(recordedRequests[1].body.context?.document_rag).toContain("No relevant passages were retrieved");
    expect(recordedRequests[1].body.candidates?.some((candidate) =>
      candidate.sourceType === "document_rag"
    )).toBe(false);
  });

  it("preserves private document isolation and returns document metadata without embedding", async () => {
    const now = new Date().toISOString();
    const insertChat = database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    );
    insertChat.run("conv-private-a", "Private A", now, now);
    insertChat.run("conv-private-b", "Private B", now, now);
    insertChat.run("conv-empty-docs", "Empty", now, now);
    const insertDocument = database.prepare(`
      INSERT INTO documents (id, name, mime_type, conversation_id, created_at, updated_at)
      VALUES (?, ?, ?, ?, ?, ?)
    `);
    insertDocument.run("doc-private-a", "private-a.txt", "text/plain", "conv-private-a", now, now);
    insertDocument.run("doc-private-b", "private-b.txt", "text/plain", "conv-private-b", now, now);
    const insertChunk = database.prepare(`
      INSERT INTO document_chunks (id, document_id, chunk_index, text, embedding_json, created_at)
      VALUES (?, ?, ?, ?, NULL, ?)
    `);
    insertChunk.run("chunk-private-a", "doc-private-a", 0, "Alyssa Grace is the private A subject.", now);
    insertChunk.run("chunk-private-b", "doc-private-b", 0, "Boris is the private B subject.", now);

    await fetch(`${apiUrl}/api/chats/conv-private-a/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Who is Alyssa Grace?" }),
    });
    expect(recordedRequests[0].body.context?.document_rag).toContain("Alyssa Grace");
    expect(recordedRequests[0].body.candidates?.some((candidate) =>
      candidate.sourceId === "doc-private-a"
    )).toBe(true);

    await fetch(`${apiUrl}/api/chats/conv-private-a/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Who is Boris?" }),
    });
    expect(recordedRequests[1].body.candidates?.some((candidate) =>
      candidate.sourceId === "doc-private-b"
    )).toBe(false);

    await fetch(`${apiUrl}/api/chats/conv-private-b/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Who is Boris?" }),
    });
    expect(recordedRequests[2].body.context?.document_rag).toContain("Boris");
    expect(recordedRequests[2].body.candidates?.some((candidate) =>
      candidate.sourceId === "doc-private-b"
    )).toBe(true);

    await fetch(`${apiUrl}/api/chats/conv-private-a/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Do you have any document now?" }),
    });
    expect(recordedRequests[3].body.context?.document_rag).toContain("private-a.txt");
    expect(recordedRequests[3].body.context?.document_rag).not.toContain("private-b.txt");
    expect(recordedRequests[3].body.candidates?.some((candidate) =>
      candidate.metadata?.documentManagement === true
    )).toBe(true);

    await fetch(`${apiUrl}/api/chats/conv-empty-docs/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "What?" }),
    });
    expect(recordedRequests[4].body.context?.document_rag).toBeUndefined();
  });

  it("routes explicit historical questions and bounded contextual follow-ups to the archive", async () => {
    const { decideRetrieval } = await import("./chat.js");
    const explicitQuestions = [
      "What do you remember from our last conversation?",
      "What did we discuss yesterday?",
      "Can you recall what we decided?",
      "Remind me what we talked about before.",
      "What approach did we previously consider?",
      "What was that idea we discussed earlier?",
    ];
    for (const question of explicitQuestions) {
      expect(decideRetrieval(question).sources.has("archive")).toBe(true);
    }

    const historicalHistory = [
      { role: "user" as const, content: "What do you remember from our last conversation?" },
      { role: "assistant" as const, content: "We discussed your learning approach." },
    ];
    expect(decideRetrieval(historicalHistory[0].content).sources.has("archive")).toBe(true);
    expect(decideRetrieval("Do you remember the learning strategy?", historicalHistory).sources.has("archive")).toBe(true);
  });

  it("does not inherit archive intent for unrelated questions or ordinary questions", async () => {
    const { decideRetrieval } = await import("./chat.js");
    const historicalHistory = [
      { role: "user" as const, content: "What do you remember from our last conversation?" },
      { role: "assistant" as const, content: "We discussed your learning approach." },
      { role: "user" as const, content: "Do you remember the learning strategy?" },
      { role: "assistant" as const, content: "The strategy focused on spaced repetition." },
    ];
    expect(decideRetrieval("What is the difference between RAM and ROM?", historicalHistory).sources.has("archive")).toBe(false);
    expect(decideRetrieval("Hi, good evening.", historicalHistory).sources.has("archive")).toBe(false);
    expect(decideRetrieval("What is a hash table?", historicalHistory).reason).toBe("general-knowledge-question");
    expect(decideRetrieval("Explain binary search.", historicalHistory).reason).toBe("general-knowledge-question");
  });

  it("makes uncertain and short substantive questions document-eligible but skips conversational messages", async () => {
    const { decideRetrieval } = await import("./chat.js");
    const eligible = [
      "do you know who is Alyssa Grace",
      "Who is Alyssa Grace?",
      "Alyssa Grace?",
      "What?",
      "Explain this concept.",
    ];
    for (const question of eligible) {
      const decision = decideRetrieval(question);
      expect(decision.sources.has("documents")).toBe(true);
      expect(decision.reason).not.toBe("ambiguous-conservative-fallback");
    }
    expect(decideRetrieval("Hi").sources.has("documents")).toBe(false);
    expect(decideRetrieval("Thanks!").sources.has("documents")).toBe(false);
    expect(decideRetrieval("Can you tell me a joke?").sources.has("documents")).toBe(false);
    expect(decideRetrieval("Do you have any document now?").action).toBe("document-management");
  });

  it("keeps Alyssa Grace in the retrieval query and does not let old history replace it", async () => {
    const now = new Date().toISOString();
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("conv-query", "Query", now, now);
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    insertMessage.run("query-old-user", "We discussed a completely unrelated topic.", "user", "conv-query", now);
    insertMessage.run("query-old-ai", "The unrelated topic was about weather.", "ai", "conv-query", now);
    const { buildRetrievalQuery } = await import("./chat.js");
    const query = buildRetrievalQuery("conv-query", "Who is Alyssa Grace?");
    expect(query).toContain("Who is Alyssa Grace?");
    expect(query).toContain("Alyssa Grace");
    expect(query).not.toContain("unrelated topic");
    expect(buildRetrievalQuery("conv-query", "What about it?")).toContain("We discussed a completely unrelated topic.");
  });

  it("retrieves archive knowledge across conversations for a contextual follow-up", async () => {
    const now = new Date().toISOString();
    const insertChat = database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    );
    insertChat.run("conv-current", "Current", now, now);
    insertChat.run("conv-other", "Other", now, now);
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    insertMessage.run("current-explicit", "What do you remember from our last conversation?", "user", "conv-current", now);
    insertMessage.run("current-assistant", "We discussed your learning approach.", "ai", "conv-current", now);
    insertMessage.run("other-user", "I used a spaced repetition learning strategy.", "user", "conv-other", now);
    insertMessage.run("other-ai", "That strategy is useful for retention.", "ai", "conv-other", now);
    database.prepare(`
      INSERT INTO conversation_archive (
        id, conversation_id, topic, topic_key, summary, important_facts, decisions,
        reasoning, constraints, unresolved_questions, source_start_message_id,
        source_end_message_id, source_start_index, source_end_index, revision,
        created_at, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `).run("archive-learning", "conv-other", "Learning strategy", "learning strategy",
      "The earlier conversation covered a spaced repetition learning strategy.",
      JSON.stringify(["Use spaced repetition for learning."]), JSON.stringify([]),
      JSON.stringify([]), JSON.stringify([]), JSON.stringify([]),
      "other-user", "other-ai", 0, 1, 1, now, now);
    database.prepare(`
      INSERT INTO memory_index (
        id, archive_chunk_id, conversation_id, topic, topic_key, description, keywords,
        status, embedding_json, created_at, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
    `).run("index-learning", "archive-learning", "conv-other", "Learning strategy",
      "learning strategy", "Spaced repetition learning strategy",
      JSON.stringify(["learning", "strategy", "spaced", "repetition"]),
      "current", now, now);

    const response = await fetch(`${apiUrl}/api/chats/conv-current/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Do you remember the learning strategy?" }),
    });
    expect(response.status).toBe(200);
    const archiveCandidate = recordedRequests[0].body.candidates?.find(
      (candidate) => candidate.sourceType === "conversation_archive"
    );
    expect(archiveCandidate?.sourceId).toBe("conv-other");
    expect(archiveCandidate?.sourceId).not.toBe("conv-current");
  });

  it("tells the model when uploaded documents have no relevant retrieved passages", async () => {
    const now = new Date().toISOString();
    database.prepare(`
      INSERT INTO documents (id, name, mime_type, created_at, updated_at)
      VALUES (?, ?, ?, ?, ?)
    `).run("doc-unrelated", "unrelated.txt", "text/plain", now, now);
    database.prepare(`
      INSERT INTO document_chunks (id, document_id, chunk_index, text, embedding_json, created_at)
      VALUES (?, ?, ?, ?, NULL, ?)
    `).run("unrelated-chunk", "doc-unrelated", 0, "This passage is about alpine flowers.", now);

    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-no-document-evidence", title: "No evidence" }),
    });
    const response = await fetch(`${apiUrl}/api/chats/conv-no-document-evidence/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "What does my document say about ocean currents?" }),
    });

    expect(response.status).toBe(200);
    expect(recordedRequests[0].body.context?.document_rag).toContain("No relevant passages were retrieved");
  });

  it("finishes a milestone stream before archive generation completes and persists the job", async () => {
    const now = new Date().toISOString();
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("conv-async-archive", "Async archive", now, now);
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    for (let index = 0; index < 6; index += 1) {
      insertMessage.run(
        `async-archive-${index}`,
        `Prior message ${index}`,
        index % 2 === 0 ? "user" : "ai",
        "conv-async-archive",
        new Date(Date.now() + index).toISOString(),
      );
    }
    mockMode = "delayed-archive";
    archiveGate = new Promise<void>((resolve) => {
      releaseArchiveGate = resolve;
    });

    const response = await fetch(`${apiUrl}/api/chats/conv-async-archive/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Trigger archive" }),
    });
    expect(response.status).toBe(200);
    expect(await Promise.race([
      response.text(),
      new Promise<string>((_resolve, reject) => setTimeout(() => reject(new Error("stream waited for archive")), 1000)),
    ])).toBe("Hello world!");
    expect(archiveJobStatusAtStreamEnd).toBe("pending");

    const messagesResponse = await fetch(`${apiUrl}/api/chats/conv-async-archive/messages`);
    const messages = await messagesResponse.json() as Array<{ role: string; content: string }>;
    expect(messages).toHaveLength(8);
    expect(messages[7]).toMatchObject({ role: "ai", content: "Hello world!" });

    const { getArchiveJob } = await import("../db/archive-jobs.repository.js");
    expect(getArchiveJob("conv-async-archive")?.status).toBe("pending");
    expect(recordedRequests.filter((request) => request.path === "/api/memory/archive")).toHaveLength(1);
    expect((database.prepare(
      "SELECT COUNT(*) AS count FROM archive_jobs WHERE conversation_id = ?"
    ).get("conv-async-archive") as { count: number }).count).toBe(1);

    const repeatedResponse = await fetch(`${apiUrl}/api/chats/conv-async-archive/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Another request while archiving" }),
    });
    expect(repeatedResponse.status).toBe(200);
    expect(await repeatedResponse.text()).toBe("Hello world!");
    expect(recordedRequests.filter((request) => request.path === "/api/memory/archive")).toHaveLength(1);

    const { retryPendingArchiveJobs } = await import("./chat.js");
    expect(await retryPendingArchiveJobs()).toBe(0);
    expect(recordedRequests.filter((request) => request.path === "/api/memory/archive")).toHaveLength(1);

    releaseArchiveGate?.();
    for (let attempt = 0; attempt < 100 && getArchiveJob("conv-async-archive")?.status !== "succeeded"; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    expect(getArchiveJob("conv-async-archive")?.status).toBe("succeeded");
    expect(recordedRequests.filter((request) => request.path === "/api/memory/archive")).toHaveLength(1);
  });

  it("recovers a persisted pending archive job on startup", async () => {
    const now = new Date().toISOString();
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("conv-startup-recovery", "Startup recovery", now, now);
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    for (let index = 0; index < 8; index += 1) {
      insertMessage.run(
        `startup-recovery-${index}`,
        `Persisted message ${index}`,
        index % 2 === 0 ? "user" : "ai",
        "conv-startup-recovery",
        new Date(Date.now() + index).toISOString(),
      );
    }
    const { getArchiveJob, recordArchiveJobPending } = await import("../db/archive-jobs.repository.js");
    recordArchiveJobPending("conv-startup-recovery", 8);
    expect(getArchiveJob("conv-startup-recovery")?.status).toBe("pending");

    const { initializeServer } = await import("../startup.js");
    expect(await initializeServer()).toBe(1);
    expect(getArchiveJob("conv-startup-recovery")?.status).toBe("succeeded");
    expect(recordedRequests.filter((request) => request.path === "/api/memory/archive")).toHaveLength(1);
  });

  it("returns a non-streaming chat response before archive generation completes", async () => {
    const now = new Date().toISOString();
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("conv-async-nonstream", "Async non-stream", now, now);
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    for (let index = 0; index < 6; index += 1) {
      insertMessage.run(
        `async-nonstream-${index}`,
        `Prior message ${index}`,
        index % 2 === 0 ? "user" : "ai",
        "conv-async-nonstream",
        new Date(Date.now() + index).toISOString(),
      );
    }
    mockMode = "delayed-archive";
    archiveGate = new Promise<void>((resolve) => {
      releaseArchiveGate = resolve;
    });

    const response = await fetch(`${apiUrl}/api/chats/conv-async-nonstream/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Trigger archive" }),
    });
    expect(response.status).toBe(200);
    const body = await Promise.race([
      response.json(),
      new Promise<never>((_resolve, reject) =>
        setTimeout(() => reject(new Error("chat response waited for archive")), 1000)
      ),
    ]) as { assistantMessage: { content: string } };
    expect(body.assistantMessage.content).toBe("non-stream reply");

    const { getArchiveJob } = await import("../db/archive-jobs.repository.js");
    expect(getArchiveJob("conv-async-nonstream")?.status).toBe("pending");
    releaseArchiveGate?.();
    for (let attempt = 0; attempt < 100 && getArchiveJob("conv-async-nonstream")?.status !== "succeeded"; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    expect(getArchiveJob("conv-async-nonstream")?.status).toBe("succeeded");
  });

  it("keeps a completed response when archive generation fails and retries the durable job", async () => {
    const now = new Date().toISOString();
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("conv-archive-failure", "Archive failure", now, now);
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    for (let index = 0; index < 6; index += 1) {
      insertMessage.run(
        `archive-failure-${index}`,
        `Prior message ${index}`,
        index % 2 === 0 ? "user" : "ai",
        "conv-archive-failure",
        new Date(Date.now() + index).toISOString(),
      );
    }
    mockMode = "archive-error";

    const response = await fetch(`${apiUrl}/api/chats/conv-archive-failure/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Trigger failing archive" }),
    });
    expect(response.status).toBe(200);
    expect(await response.text()).toBe("Hello world!");

    const { getArchiveJob } = await import("../db/archive-jobs.repository.js");
    const { retryPendingArchiveJobs } = await import("./chat.js");
    for (let attempt = 0; attempt < 100 && getArchiveJob("conv-archive-failure")?.status !== "failed"; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    expect(getArchiveJob("conv-archive-failure")?.status).toBe("failed");
    expect(getArchiveJob("conv-archive-failure")?.lastError).toContain("mock archive failure");
    expect((await (await fetch(`${apiUrl}/api/chats/conv-archive-failure/messages`)).json())
      .map((message: { role: string }) => message.role)).toEqual([
        "user", "ai", "user", "ai", "user", "ai", "user", "ai",
      ]);

    database.prepare("UPDATE archive_jobs SET next_retry_at = ? WHERE conversation_id = ?")
      .run(new Date(Date.now() - 1000).toISOString(), "conv-archive-failure");
    mockMode = "ok";
    expect(await retryPendingArchiveJobs()).toBe(1);
    expect(getArchiveJob("conv-archive-failure")?.status).toBe("succeeded");
  });

  it("generates and indexes topic memory after an eight-message chat milestone", async () => {
    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-archive", title: "Archive" }),
    });

    for (let turn = 0; turn < 4; turn += 1) {
      const response = await fetch(`${apiUrl}/api/chats/conv-archive/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: `Durable sample discussion ${turn}` }),
      });
      expect(response.status).toBe(200);
    }

    const { getArchiveJob } = await import("../db/archive-jobs.repository.js");
    for (let attempt = 0; attempt < 100 && getArchiveJob("conv-archive")?.status !== "succeeded"; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    const archiveRequests = recordedRequests.filter((request) => request.path === "/api/memory/archive");
    expect(archiveRequests).toHaveLength(1);
    const response = await fetch(`${apiUrl}/api/conversations/conv-archive`);
    const archive = await response.json() as { entries: Array<{ sourceStartIndex: number; sourceEndIndex: number }> };
    expect(archive.entries).toHaveLength(1);
    expect(archive.entries[0]).toMatchObject({ sourceStartIndex: 0, sourceEndIndex: 7 });

    const searchResponse = await fetch(`${apiUrl}/api/memory/search`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: "sample archive discussion" }),
    });
    const search = await searchResponse.json() as { entries: Array<{ topic: string }> };
    expect(search.entries[0].topic).toBe("Sample discussion");
  });

  it("caps forwarded history to the 20 most recent persisted messages", async () => {
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("conv-cap", "Cap test", "2026-12-24T10:00:00.000Z", "2026-12-24T10:00:00.000Z");

    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    for (let i = 0; i < 24; i += 1) {
      const role = i % 2 === 0 ? "user" : "ai";
      const ts = new Date(Date.UTC(2026, 11, 24, 10, 0, i)).toISOString();
      insertMessage.run(`m-${i}`, `msg-${i}`, role, "conv-cap", ts);
    }

    const res = await fetch(`${apiUrl}/api/chats/conv-cap/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "latest" }),
    });
    expect(res.status).toBe(200);
    await res.text();

    const sentHistory = recordedRequests[0].body.messages || [];
    expect(sentHistory).toHaveLength(20);
    expect(sentHistory[0]).toEqual({ role: "user", content: "msg-4" });
    expect(sentHistory[19]).toEqual({ role: "assistant", content: "msg-23" });
  });

  it("does not persist partial assistant responses when the upstream stream drops", async () => {
    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-drop", title: "Drop test" }),
    });

    mockMode = "abort-mid-stream";
    let sawError = false;
    try {
      const res = await fetch(`${apiUrl}/api/chats/conv-drop/messages/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: "Tell me a long story" }),
      });
      await res.text();
    } catch {
      sawError = true;
    }

    expect(sawError).toBe(true);
    const messagesRes = await fetch(`${apiUrl}/api/chats/conv-drop/messages`);
    const messages = (await messagesRes.json()) as Array<{ role: string; content: string }>;
    expect(messages.map((m) => [m.role, m.content])).toEqual([
      ["user", "Tell me a long story"],
    ]);
  });

  it("does not persist empty responses on non-streaming or streaming endpoints", async () => {
    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-empty", title: "Empty test" }),
    });

    mockMode = "empty";
    const nonStreamRes = await fetch(`${apiUrl}/api/chats/conv-empty/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "First" }),
    });
    expect(nonStreamRes.status).toBe(502);

    const streamRes = await fetch(`${apiUrl}/api/chats/conv-empty/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Second" }),
    });
    expect(streamRes.status).toBe(200);
    expect(await streamRes.text()).toBe("");

    const messagesRes = await fetch(`${apiUrl}/api/chats/conv-empty/messages`);
    const messages = (await messagesRes.json()) as Array<{ role: string; content: string }>;
    expect(messages.map((m) => [m.role, m.content])).toEqual([
      ["user", "First"],
      ["user", "Second"],
    ]);
  });

  it("does not persist partial assistant responses when the client aborts mid-stream", async () => {
    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-abort", title: "Abort test" }),
    });

    const controller = new AbortController();
    let aborted = false;
    try {
      const res = await fetch(`${apiUrl}/api/chats/conv-abort/messages/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: "Stop me halfway" }),
        signal: controller.signal,
      });
      const reader = res.body!.getReader();
      await reader.read();
      controller.abort();
      await reader.cancel();
    } catch {
      aborted = true;
    }

    expect(aborted || controller.signal.aborted).toBe(true);
    await new Promise((resolve) => setTimeout(resolve, 60));

    const messagesRes = await fetch(`${apiUrl}/api/chats/conv-abort/messages`);
    const messages = (await messagesRes.json()) as Array<{ role: string; content: string }>;
    expect(messages.map((m) => [m.role, m.content])).toEqual([
      ["user", "Stop me halfway"],
    ]);
  });

  it("moves a conversation to the top of the list after new activity", async () => {
    const olderTs = new Date(Date.now() - 120_000).toISOString();
    const newerTs = new Date(Date.now() - 60_000).toISOString();
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("older", "Older", olderTs, olderTs);
    database.prepare(
      "INSERT INTO chats (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)"
    ).run("newer", "Newer", newerTs, newerTs);

    const res = await fetch(`${apiUrl}/api/chats/older/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "Wake up" }),
    });
    await res.text();

    const listRes = await fetch(`${apiUrl}/api/chats`);
    const chats = (await listRes.json()) as Array<{ id: string }>;
    expect(chats.map((chat) => chat.id)).toEqual(["older", "newer"]);
  });

  it("records failed archive jobs without overwriting valid memory and retries cleanly", async () => {
    await fetch(`${apiUrl}/api/chats`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: "conv-retry", title: "Retry test" }),
    });

    // Seed 8 messages and one valid existing archive chunk.
    const insertMessage = database.prepare(
      "INSERT INTO messages (id, content, role, conversation_id, created_at) VALUES (?, ?, ?, ?, ?)"
    );
    for (let i = 0; i < 8; i += 1) {
      insertMessage.run(
        `retry-msg-${i}`,
        `Message ${i}`,
        i % 2 === 0 ? "user" : "ai",
        "conv-retry",
        new Date(Date.UTC(2026, 11, 26, 10, 0, i)).toISOString(),
      );
    }

    const { saveArchiveChunks, getConversationArchive } = await import(
      "../services/memory/persistent-memory.service.js"
    );
    const { getChatMessages } = await import("../db/chat.repository.js");
    const { updateConversationArchive } = await import("./chat.js");
    const { getArchiveJob } = await import("../db/archive-jobs.repository.js");
    const { AIServiceClient } = await import("../services/ai-service.client.js");

    saveArchiveChunks(
      "conv-retry",
      [{
        topic: "Stable decision",
        summary: "Keep SQLite local storage.",
        importantFacts: ["Database is local."],
        decisions: ["Use SQLite."],
        reasoning: ["No cloud dependency."],
        constraints: [],
        unresolvedQuestions: [],
        sourceStartIndex: 0,
        sourceEndIndex: 1,
      }],
      getChatMessages("conv-retry"),
    );

    // 1. Timeout failure
    const timeoutClient = {
      generateConversationArchive: async () => {
        throw new Error("Ollama archive generation timed out after 300s");
      },
      embedTexts: async () => [],
    } as unknown as InstanceType<typeof AIServiceClient>;
    expect(await updateConversationArchive("conv-retry", { force: true, client: timeoutClient })).toBe(false);
    expect(getConversationArchive("conv-retry")[0].summary).toBe("Keep SQLite local storage.");
    expect(getConversationArchive("conv-retry")[0].revision).toBe(1);
    const afterTimeout = getArchiveJob("conv-retry");
    expect(afterTimeout?.status).toBe("failed");
    expect(afterTimeout?.attempts).toBe(1);
    expect(afterTimeout?.lastError).toContain("timed out");

    // 2. Invalid JSON failure
    const invalidJsonClient = {
      generateConversationArchive: async () => {
        throw new Error("AI service request failed for /api/memory/archive: 502 Ollama returned invalid archive JSON");
      },
      embedTexts: async () => [],
    } as unknown as InstanceType<typeof AIServiceClient>;
    expect(await updateConversationArchive("conv-retry", { force: true, client: invalidJsonClient })).toBe(false);
    expect(getConversationArchive("conv-retry")[0].revision).toBe(1);
    expect(getArchiveJob("conv-retry")?.attempts).toBe(2);

    // 3. Exhausted after max_attempts (3)
    const offlineClient = {
      generateConversationArchive: async () => {
        throw new Error("fetch failed: connection refused");
      },
      embedTexts: async () => [],
    } as unknown as InstanceType<typeof AIServiceClient>;
    expect(await updateConversationArchive("conv-retry", { force: true, client: offlineClient })).toBe(false);
    expect(getArchiveJob("conv-retry")?.status).toBe("exhausted");
    expect(getArchiveJob("conv-retry")?.attempts).toBe(3);

    // 4. Invalid DB write payload leaves previous valid memory intact
    const badChunkClient = {
      generateConversationArchive: async () => ({
        conversationId: "conv-retry",
        chunks: [{
          topic: "Stable decision",
          summary: "",
          importantFacts: [],
          decisions: [],
          reasoning: [],
          constraints: [],
          unresolvedQuestions: [],
          sourceStartIndex: 0,
          sourceEndIndex: 1,
          status: "current" as const,
        }],
      }),
      embedTexts: async () => [],
    } as unknown as InstanceType<typeof AIServiceClient>;
    expect(await updateConversationArchive("conv-retry", { force: true, client: badChunkClient })).toBe(false);
    expect(getConversationArchive("conv-retry")[0].summary).toBe("Keep SQLite local storage.");
    expect(getConversationArchive("conv-retry")[0].revision).toBe(1);

    // Jobs endpoint surfaces the failed/exhausted job cleanly
    const jobsRes = await fetch(`${apiUrl}/api/memory/archive-jobs?status=exhausted`);
    expect(jobsRes.status).toBe(200);
    const jobsBody = (await jobsRes.json()) as { jobs: Array<{ conversationId: string; status: string }> };
    expect(jobsBody.jobs.some((job) => job.conversationId === "conv-retry")).toBe(true);

    // 5. Successful recovery creates a single revision increment without duplicates
    const okClient = {
      generateConversationArchive: async () => ({
        conversationId: "conv-retry",
        chunks: [{
          topic: "Stable decision",
          summary: "Keep SQLite local storage with transactional migrations.",
          importantFacts: ["Database is local."],
          decisions: ["Use SQLite."],
          reasoning: ["No cloud dependency."],
          constraints: [],
          unresolvedQuestions: [],
          sourceStartIndex: 0,
          sourceEndIndex: 7,
          status: "current" as const,
        }],
      }),
      embedTexts: async () => {
        throw new Error("no embedding model");
      },
    } as unknown as InstanceType<typeof AIServiceClient>;
    expect(await updateConversationArchive("conv-retry", { force: true, client: okClient })).toBe(true);
    const updated = getConversationArchive("conv-retry");
    expect(updated).toHaveLength(1);
    expect(updated[0].revision).toBe(2);
    expect(updated[0].sourceEndIndex).toBe(7);
    expect(getArchiveJob("conv-retry")?.status).toBe("succeeded");
  });
});
