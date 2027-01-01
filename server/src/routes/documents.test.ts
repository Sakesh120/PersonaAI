import { mkdtempSync, rmSync } from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";

let tempDir = "";
let mockAiServer: http.Server;
let apiServer: http.Server;
let apiUrl = "";
let database: typeof import("../db/database.js")["database"];

async function listen(server: http.Server): Promise<string> {
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Could not bind test server");
  return `http://127.0.0.1:${address.port}`;
}

async function close(server: http.Server | undefined): Promise<void> {
  if (!server) return;
  await new Promise<void>((resolve, reject) =>
    server.close((error) => error ? reject(error) : resolve())
  );
}

describe("local document retrieval", () => {
  beforeAll(async () => {
    tempDir = mkdtempSync(path.join(os.tmpdir(), "personaai-documents-test-"));
    mockAiServer = http.createServer(async (req, res) => {
      const bodyChunks: Buffer[] = [];
      for await (const chunk of req) bodyChunks.push(Buffer.from(chunk));
      const body = JSON.parse(Buffer.concat(bodyChunks).toString("utf8")) as { texts?: string[] };
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({
        embeddings: (body.texts ?? []).map((text) =>
          /desert|water/i.test(text) ? [0, 1] : [1, 0]
        ),
      }));
    });
    const mockAiUrl = await listen(mockAiServer);
    process.env.DATA_DIR = tempDir;
    process.env.AI_SERVICE_URL = mockAiUrl;

    const dbModule = await import("../db/database.js");
    database = dbModule.database;
    const { app } = await import("../app.js");
    apiServer = http.createServer(app);
    apiUrl = await listen(apiServer);
  });

  beforeEach(() => {
    database.exec("DELETE FROM documents;");
  });

  afterAll(async () => {
    await close(apiServer);
    await close(mockAiServer);
    database?.close();
    if (tempDir) rmSync(tempDir, { recursive: true, force: true });
  });

  it("indexes text separately and retrieves it by keyword or local embedding", async () => {
    const form = new FormData();
    form.append(
      "file",
      new Blob([
        "Alpine flora includes hardy plants adapted to cold mountain conditions.\n\n"
          + "Desert ecosystems conserve water through specialized root systems.",
      ], { type: "text/plain" }),
      "field-notes.txt",
    );
    const upload = await fetch(`${apiUrl}/api/documents/upload`, { method: "POST", body: form });
    expect(upload.status).toBe(201);
    const document = await upload.json() as {
      id: string;
      name: string;
      mimeType: string;
      size: number;
      chunkCount: number;
    };
    expect(document).toMatchObject({
      name: "field-notes.txt",
      mimeType: "text/plain",
      size: new TextEncoder().encode(
        "Alpine flora includes hardy plants adapted to cold mountain conditions.\n\n"
          + "Desert ecosystems conserve water through specialized root systems.",
      ).length,
    });
    expect(document.chunkCount).toBe(2);

    const listedResponse = await fetch(`${apiUrl}/api/documents`);
    const listed = await listedResponse.json() as Array<{ id: string; name: string; mimeType: string; size: number }>;
    expect(listed).toContainEqual({
      id: document.id,
      name: "field-notes.txt",
      mimeType: "text/plain",
      size: document.size,
      conversationId: null,
      createdAt: expect.any(String),
      updatedAt: expect.any(String),
      chunkCount: 2,
    });

    const keywordResponse = await fetch(`${apiUrl}/api/documents/search`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: "Alpine flora" }),
    });
    const keywordMatches = await keywordResponse.json() as Array<{ text: string }>;
    expect(keywordMatches).toHaveLength(1);
    expect(keywordMatches[0].text).toContain("Alpine flora");

    const semanticResponse = await fetch(`${apiUrl}/api/documents/search`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: "mountain plant species" }),
    });
    const semanticMatches = await semanticResponse.json() as Array<{ semanticSimilarity: number }>;
    expect(semanticMatches[0].semanticSimilarity).toBeCloseTo(1);

    const duplicateNameForm = new FormData();
    duplicateNameForm.append(
      "file",
      new Blob(["Coastal tide pools support resilient marine life."], { type: "application/octet-stream" }),
      "field-notes.txt",
    );
    const duplicateNameUpload = await fetch(`${apiUrl}/api/documents/upload`, {
      method: "POST",
      body: duplicateNameForm,
    });
    expect(duplicateNameUpload.status).toBe(201);
    const duplicateNameDocument = await duplicateNameUpload.json() as {
      id: string;
      name: string;
      mimeType: string;
    };
    expect(duplicateNameDocument.name).toBe(document.name);
    expect(duplicateNameDocument.id).not.toBe(document.id);
    expect(duplicateNameDocument.mimeType).toBe("text/plain");

    const duplicateListing = await fetch(`${apiUrl}/api/documents`);
    const duplicateDocuments = await duplicateListing.json() as Array<{ id: string; name: string }>;
    expect(duplicateDocuments.filter((item) => item.name === "field-notes.txt")).toHaveLength(2);
    expect(new Set(duplicateDocuments.map((item) => item.id)).size).toBe(2);

    const removed = await fetch(`${apiUrl}/api/documents/${document.id}`, { method: "DELETE" });
    expect(removed.status).toBe(204);
    expect((database.prepare("SELECT COUNT(*) AS count FROM document_chunks WHERE document_id = ?")
      .get(document.id) as { count: number }).count).toBe(0);
    const remaining = await fetch(`${apiUrl}/api/documents`);
    expect(await remaining.json()).toMatchObject([{
      id: duplicateNameDocument.id,
      name: "field-notes.txt",
    }]);
    const deletedSearch = await fetch(`${apiUrl}/api/documents/search`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: "desert water ecosystems" }),
    });
    expect(await deletedSearch.json()).toEqual([]);
    const deleteRemaining = await fetch(`${apiUrl}/api/documents/${duplicateNameDocument.id}`, {
      method: "DELETE",
    });
    expect(deleteRemaining.status).toBe(204);
    expect(await (await fetch(`${apiUrl}/api/documents`)).json()).toEqual([]);
  });

  it("rejects unsupported binary documents", async () => {
    const form = new FormData();
    form.append("file", new Blob(["not parsed"], { type: "application/pdf" }), "scan.pdf");
    const response = await fetch(`${apiUrl}/api/documents/upload`, { method: "POST", body: form });
    expect(response.status).toBe(415);
  });

  it("isolates conversation-owned documents and allows legacy global documents", async () => {
    const upload = async (name: string, text: string, conversationId?: string) => {
      const form = new FormData();
      form.append("file", new Blob([text], { type: "text/plain" }), name);
      if (conversationId) form.append("conversationId", conversationId);
      const response = await fetch(`${apiUrl}/api/documents/upload`, {
        method: "POST",
        body: form,
      });
      expect(response.status).toBe(201);
    };
    const search = async (query: string, conversationId: string) => {
      const response = await fetch(`${apiUrl}/api/documents/search`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query, conversationId }),
      });
      return response.json() as Promise<Array<{ text: string }>>;
    };

    await upload("a-private.txt", "Conversation A private alpha signal.", "conv-a");
    await upload("b-private.txt", "Conversation B private beta signal.", "conv-b");
    await upload("global.txt", "Legacy global shared gamma signal.");

    const aResults = await search("alpha signal", "conv-a");
    expect(aResults.some((item) => item.text.includes("alpha signal"))).toBe(true);
    expect(aResults.some((item) => item.text.includes("beta signal"))).toBe(false);

    const bResults = await search("alpha signal", "conv-b");
    expect(bResults.some((item) => item.text.includes("alpha signal"))).toBe(false);
    expect(bResults.some((item) => item.text.includes("gamma signal"))).toBe(true);

    const globalA = await search("gamma signal", "conv-a");
    const globalB = await search("gamma signal", "conv-b");
    expect(globalA.some((item) => item.text.includes("gamma signal"))).toBe(true);
    expect(globalB.some((item) => item.text.includes("gamma signal"))).toBe(true);
  });
});
