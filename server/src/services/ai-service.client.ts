export type ContextCandidateSourceType =
  | "conversation_history"
  | "conversation_archive"
  | "document_rag"
  | "user_profile"
  | "system_notice";

export interface ContextCandidate {
  id: string;
  sourceType: ContextCandidateSourceType;
  content: string;
  sourceId?: string;
  sourceName?: string;
  retrievalScore?: number;
  semanticSimilarity?: number;
  role?: "user" | "assistant" | "system";
  timestamp?: string;
  position?: number;
  metadata?: Record<string, unknown>;
}

type ChatRequest = {
  message: string;
  conversationId?: string;
  context?: Record<string, string>;
  messages?: Array<{ role: "user" | "assistant"; content: string }>;
  candidates?: ContextCandidate[];
};

type ArchiveRequest = {
  conversationId: string;
  messages: Array<{ role: "user" | "assistant"; content: string; sourceIndex: number }>;
  existingTopics: string[];
};

export class AIServiceClient {
  constructor(private readonly baseUrl: string = process.env.AI_SERVICE_URL || "http://127.0.0.1:8000") {}

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      headers: {
        "Content-Type": "application/json",
        ...(init.headers || {})
      }
    });

    if (!response.ok) {
      const errorText = await response.text();
      throw new Error(`AI service request failed for ${path}: ${response.status} ${errorText || response.statusText}`);
    }

    return response.json() as Promise<T>;
  }

  async healthCheck(): Promise<{
    ok: boolean;
    status?: string;
    service?: string;
    ollama?: { available: boolean; message?: string; models?: string[] };
    model?: string;
    num_ctx?: number;
    configured_model_installed?: boolean | null;
    active_generations?: number;
    resource_availability?: Record<string, unknown>;
  }> {
    return this.request("/api/health");
  }

  async getHardware(refresh = false): Promise<Record<string, unknown>> {
    const query = refresh ? "?refresh=true" : "";
    return this.request(`/api/hardware${query}`);
  }

  async getInstalledModels(): Promise<Record<string, unknown>> {
    return this.request("/api/models/installed");
  }

  async getModelCatalog(): Promise<Record<string, unknown>> {
    return this.request("/api/models/catalog");
  }

  async getModelRecommendations(options?: {
    refreshHardware?: boolean;
    includeCatalog?: boolean;
    multitaskingProfile?: string;
  }): Promise<Record<string, unknown>> {
    const params = new URLSearchParams();
    if (options?.refreshHardware) params.set("refresh_hardware", "true");
    if (options?.includeCatalog === false) params.set("include_catalog", "false");
    if (options?.multitaskingProfile) params.set("multitasking_profile", options.multitaskingProfile);
    const suffix = params.toString() ? `?${params.toString()}` : "";
    return this.request(`/api/models/recommendations${suffix}`);
  }

  async getRuntimeFit(options?: {
    model?: string;
    numCtx?: number;
  }): Promise<Record<string, unknown>> {
    const params = new URLSearchParams();
    if (options?.model) params.set("model", options.model);
    if (options?.numCtx !== undefined) params.set("num_ctx", String(options.numCtx));
    const suffix = params.toString() ? `?${params.toString()}` : "";
    return this.request(`/api/models/runtime-fit${suffix}`);
  }

  async checkModelFit(payload: { model: string; num_ctx: number }): Promise<Record<string, unknown>> {
    return this.request("/api/models/check-fit", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async getModelConfig(): Promise<Record<string, unknown>> {
    return this.request("/api/models/config");
  }

  async updateModelConfig(payload: {
    model?: string;
    num_ctx?: number;
    context_profile?: string;
    multitasking_profile?: string;
    temperature?: number;
    source?: string;
  }): Promise<Record<string, unknown>> {
    return this.request("/api/models/config", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  }

  async pullModelStream(model: string, signal?: AbortSignal): Promise<Response> {
    return fetch(`${this.baseUrl}/api/models/pull`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ model }),
      signal,
    });
  }

  async chat(payload: ChatRequest): Promise<{ response: string; conversationId: string; route?: string; model?: string; sources?: unknown[] }> {
    return this.request<{ response: string; conversationId: string; route?: string; model?: string; sources?: unknown[] }>("/api/chat", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }

  async streamChat(payload: ChatRequest, signal?: AbortSignal): Promise<Response> {
    return fetch(`${this.baseUrl}/api/chat/stream`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
      signal,
    });
  }

  async generateConversationArchive(payload: ArchiveRequest): Promise<{
    conversationId: string;
    chunks: Array<{
      topic: string;
      summary: string;
      importantFacts: string[];
      decisions: string[];
      reasoning: string[];
      constraints: string[];
      unresolvedQuestions: string[];
      sourceStartIndex: number;
      sourceEndIndex: number;
      status: "current" | "superseded";
    }>;
  }> {
    return this.request("/api/memory/archive", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async embedTexts(texts: string[]): Promise<number[][]> {
    const response = await this.request<{ embeddings: number[][] }>("/api/memory/embed", {
      method: "POST",
      body: JSON.stringify({ texts }),
    });
    if (
      !Array.isArray(response.embeddings)
      || response.embeddings.length !== texts.length
      || response.embeddings.some((vector) =>
        !Array.isArray(vector) || vector.length === 0
        || vector.some((value) => typeof value !== "number" || !Number.isFinite(value))
      )
    ) {
      throw new Error("AI service returned invalid memory embeddings");
    }
    return response.embeddings;
  }

  async uploadDocument(payload: { name: string; buffer: Buffer }): Promise<{ id: string; name: string; createdAt: string }> {
    const formData = new FormData();
    const fileBlob = new Blob([new Uint8Array(payload.buffer)], { type: "application/octet-stream" });
    formData.append("file", fileBlob, payload.name);

    const response = await fetch(`${this.baseUrl}/api/documents/upload`, {
      method: "POST",
      body: formData
    });

    if (!response.ok) {
      const errorText = await response.text();
      throw new Error(`AI service upload failed: ${response.status} ${errorText || response.statusText}`);
    }

    return response.json() as Promise<{ id: string; name: string; createdAt: string }>;
  }

  async listDocuments(): Promise<Array<{ id: string; name: string; createdAt: string }>> {
    return this.request<Array<{ id: string; name: string; createdAt: string }>>("/api/documents");
  }

  async searchDocuments(query: string, limit = 5): Promise<Array<{ id: string; score: number; text: string }>> {
    return this.request<Array<{ id: string; score: number; text: string }>>("/api/documents/search", {
      method: "POST",
      body: JSON.stringify({ query, limit })
    });
  }

  async searchMemory(conversationId: string): Promise<{ conversationId: string; entries: unknown[] }> {
    return this.request<{ conversationId: string; entries: unknown[] }>("/api/memory/search", {
      method: "POST",
      body: JSON.stringify({ conversationId })
    });
  }

  async getConversation(conversationId: string): Promise<{ conversationId: string; entries: unknown[] }> {
    return this.request<{ conversationId: string; entries: unknown[] }>(`/api/conversations/${encodeURIComponent(conversationId)}`);
  }

  async executeTool(name: string, input: Record<string, unknown>) {
    return this.request(`/api/tools/execute`, {
      method: "POST",
      body: JSON.stringify({ name, input })
    });
  }
}