import { mkdtempSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";

let tempDir = "";
let database: typeof import("../../db/database.js")["database"];
let memory: typeof import("./persistent-memory.service.js");
let addMessage: typeof import("../../db/chat.repository.js")["addMessage"];
let createChatIfMissing: typeof import("../../db/chat.repository.js")["createChatIfMissing"];
const originalDataDir = process.env.DATA_DIR;

describe("persistent selective memory", () => {
  beforeAll(async () => {
    tempDir = mkdtempSync(path.join(os.tmpdir(), "personaai-memory-test-"));
    process.env.DATA_DIR = tempDir;
    const [dbModule, chatRepository, memoryModule] = await Promise.all([
      import("../../db/database.js"),
      import("../../db/chat.repository.js"),
      import("./persistent-memory.service.js"),
    ]);
    database = dbModule.database;
    addMessage = chatRepository.addMessage;
    createChatIfMissing = chatRepository.createChatIfMissing;
    memory = memoryModule;
  });

  beforeEach(() => {
    database.exec("DELETE FROM chats; DELETE FROM user_profile;");
  });

  afterAll(() => {
    database?.close();
    if (originalDataDir === undefined) delete process.env.DATA_DIR;
    else process.env.DATA_DIR = originalDataDir;
    if (tempDir) rmSync(tempDir, { recursive: true, force: true });
  });

  it("updates explicit stable preferences but ignores temporary requests", () => {
    createChatIfMissing("profile-conversation", "Profile");
    const first = addMessage(
      "profile-conversation",
      "I prefer detailed explanations without unnecessary fragmentation.",
      "user",
    );
    memory.learnExplicitPreference(first.content, first.id);
    const updated = addMessage(
      "profile-conversation",
      "Actually, I prefer conceptually deep but consolidated explanations.",
      "user",
    );
    memory.learnExplicitPreference(updated.content, updated.id);
    memory.learnExplicitPreference("I prefer concise explanations for now.", updated.id);

    const profile = memory.listUserProfile();
    expect(profile).toHaveLength(1);
    expect(profile[0].value).toBe("conceptually deep but consolidated explanations");
    expect(profile[0].sourceMessageId).toBe(updated.id);
    expect(memory.retrieveRelevantProfile("How should explanations be formatted?")).toHaveLength(1);
  });

  it("resolves indexed archive chunks and ranks semantic matches with stored vectors", () => {
    createChatIfMissing("archive-conversation", "Archive");
    const messages = [
      addMessage("archive-conversation", "We compared React and Vue ecosystems.", "user"),
      addMessage("archive-conversation", "React was selected for the existing project.", "ai"),
    ];
    memory.saveArchiveChunks("archive-conversation", [{
      topic: "Frontend framework decision",
      summary: "The project will keep React because the current UI already uses it.",
      importantFacts: ["The renderer is built with React."],
      decisions: ["Continue using React."],
      reasoning: ["Avoid an unnecessary rewrite and preserve existing components."],
      constraints: ["The current desktop renderer uses React."],
      unresolvedQuestions: [],
      sourceStartIndex: 0,
      sourceEndIndex: 1,
      embedding: [1, 0],
    }], messages);

    expect(memory.retrieveConversationMemories("React renderer decision")).toHaveLength(1);
    const semanticResult = memory.retrieveConversationMemories("UI framework choice", 5, [1, 0]);
    expect(semanticResult).toHaveLength(1);
    expect(semanticResult[0].semanticSimilarity).toBeCloseTo(1);
    expect(semanticResult[0].provenance.sourceStartMessageId).toBe(messages[0].id);
  });

  it("keeps a valid archive revision when an incomplete update is rejected", () => {
    createChatIfMissing("safe-update", "Safe update");
    const messages = [
      addMessage("safe-update", "We selected SQLite for storage.", "user"),
      addMessage("safe-update", "The choice keeps persistence local.", "ai"),
    ];
    const validChunk = {
      topic: "Persistence decision",
      summary: "SQLite is used to keep app persistence local.",
      importantFacts: [],
      decisions: ["Use SQLite."],
      reasoning: ["The application is local-first."],
      constraints: [],
      unresolvedQuestions: [],
      sourceStartIndex: 0,
      sourceEndIndex: 1,
    };
    memory.saveArchiveChunks("safe-update", [validChunk], messages);

    expect(() => memory.saveArchiveChunks("safe-update", [{
      ...validChunk,
      summary: "",
    }], messages)).toThrow("valid, non-empty topic chunks");
    const [persisted] = memory.getConversationArchive("safe-update");
    expect(persisted.summary).toBe(validChunk.summary);
    expect(persisted.revision).toBe(1);
  });

  it("updates the existing topic chunk and index instead of creating duplicates", () => {
    createChatIfMissing("archive-revision", "Archive revision");
    const messages = [
      addMessage("archive-revision", "The project uses SQLite.", "user"),
      addMessage("archive-revision", "It keeps storage on-device.", "ai"),
    ];
    const initial = {
      topic: "Local persistence",
      summary: "SQLite is used for local persistence.",
      importantFacts: [],
      decisions: ["Use SQLite."],
      reasoning: ["Keep data local."],
      constraints: [],
      unresolvedQuestions: [],
      sourceStartIndex: 0,
      sourceEndIndex: 1,
    };
    const [first] = memory.saveArchiveChunks("archive-revision", [initial], messages);
    const [revised] = memory.saveArchiveChunks("archive-revision", [{
      ...initial,
      summary: "SQLite remains the local persistence layer.",
    }], messages);

    expect(revised.id).toBe(first.id);
    expect(revised.revision).toBe(2);
    expect(memory.getMemoryCounts()).toMatchObject({ archiveChunks: 1, indexRecords: 1 });
  });

  it("marks replaced knowledge superseded while retaining historical lookup", () => {
    createChatIfMissing("earlier-choice", "Earlier");
    createChatIfMissing("later-choice", "Later");
    const earlierMessages = [
      addMessage("earlier-choice", "We considered React for the interface.", "user"),
      addMessage("earlier-choice", "React was the initial choice.", "ai"),
    ];
    const laterMessages = [
      addMessage("later-choice", "We revisited the frontend framework.", "user"),
      addMessage("later-choice", "Vue is now selected.", "ai"),
    ];
    const base = {
      topic: "Frontend framework",
      importantFacts: [],
      decisions: ["Select a framework."],
      reasoning: ["The framework should suit the application."],
      constraints: [],
      unresolvedQuestions: [],
      sourceStartIndex: 0,
      sourceEndIndex: 1,
    };
    memory.saveArchiveChunks("earlier-choice", [{
      ...base,
      summary: "React was chosen initially.",
    }], earlierMessages);
    memory.saveArchiveChunks("later-choice", [{
      ...base,
      summary: "Vue is the current framework.",
    }], laterMessages);

    expect(memory.retrieveConversationMemories("current Vue framework")).toHaveLength(1);
    const historical = memory.retrieveConversationMemories("previous React framework decision");
    expect(historical.some((item) => item.status === "superseded")).toBe(true);
    expect(memory.retrieveConversationMemories(
      "previous React framework decision",
      5,
      undefined,
      { conversationId: "earlier-choice", topic: "Frontend framework" },
    )).toHaveLength(1);
    expect(memory.getMemoryCounts()).toMatchObject({
      archiveChunks: 2,
      indexRecords: 2,
    });
  });
});
