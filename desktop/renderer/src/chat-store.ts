const API_BASE_URL = (import.meta.env.VITE_API_URL || "http://127.0.0.1:3001").replace(/\/$/, "")

export interface ChatMessage {
  id: number | string
  sender: "user" | "ai"
  text: string
  status?: "complete" | "interrupted" | "error"
}

export interface ChatConversation {
  id: string
  title: string
  created_at: string
  updated_at: string
}

interface ChatSnapshot {
  conversationId: string
  messages: ChatMessage[]
  isTyping: boolean
  hasStartedStreaming: boolean
}

const listeners = new Set<() => void>()
let activeRequest: AbortController | null = null
let activeAssistantMessageId: string | null = null

let snapshot: ChatSnapshot = {
  conversationId: "",
  messages: [],
  isTyping: false,
  hasStartedStreaming: false,
}

function publish(nextSnapshot: ChatSnapshot): void {
  snapshot = nextSnapshot
  listeners.forEach((listener) => listener())
}

function updateMessages(update: (messages: ChatMessage[]) => ChatMessage[]): void {
  publish({ ...snapshot, messages: update(snapshot.messages) })
}

export function subscribeToChat(listener: () => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export function getChatSnapshot(): ChatSnapshot {
  return snapshot
}

export async function listChatConversations(signal?: AbortSignal): Promise<ChatConversation[]> {
  const response = await fetch(`${API_BASE_URL}/api/chats`, { signal })
  if (!response.ok) {
    throw new Error(`Could not load conversations (${response.status})`)
  }
  return response.json() as Promise<ChatConversation[]>
}

export async function createChatConversation(): Promise<ChatConversation> {
  const response = await fetch(`${API_BASE_URL}/api/chats`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: crypto.randomUUID(), title: "New chat" }),
  })
  if (!response.ok) {
    throw new Error(`Could not create conversation (${response.status})`)
  }
  return response.json() as Promise<ChatConversation>
}

export async function loadChatMessages(
  conversationId: string,
  signal?: AbortSignal
): Promise<ChatMessage[]> {
  const response = await fetch(
    `${API_BASE_URL}/api/chats/${encodeURIComponent(conversationId)}/messages`,
    { signal }
  )
  if (!response.ok) {
    throw new Error(`Could not load conversation (${response.status})`)
  }
  const messages = await response.json() as Array<{
    id: string
    content: string
    role: "user" | "ai" | "system"
  }>
  return messages
    .filter((message): message is { id: string; content: string; role: "user" | "ai" } =>
      message.role === "user" || message.role === "ai"
    )
    .map((message) => ({
      id: message.id,
      sender: message.role,
      text: message.content,
      status: "complete" as const,
    }))
}

export function setChatMessages(messages: ChatMessage[], conversationId?: string): void {
  if (conversationId !== undefined && conversationId !== snapshot.conversationId) {
    const controller = activeRequest
    activeRequest = null
    activeAssistantMessageId = null
    controller?.abort()
    publish({
      conversationId,
      messages,
      isTyping: false,
      hasStartedStreaming: false,
    })
    return
  }

  publish({
    ...snapshot,
    conversationId: conversationId ?? snapshot.conversationId,
    messages,
  })
}

export async function sendChatMessage(message: string, conversationId: string): Promise<void> {
  if (snapshot.isTyping || !conversationId) return

  const userMessage: ChatMessage = {
    id: crypto.randomUUID(),
    sender: "user",
    text: message,
    status: "complete",
  }
  const assistantMessageId = crypto.randomUUID()
  const controller = new AbortController()
  activeRequest = controller
  activeAssistantMessageId = assistantMessageId

  const isCurrentRequest = () =>
    activeRequest === controller && snapshot.conversationId === conversationId

  publish({
    conversationId,
    messages: [
      ...snapshot.messages,
      userMessage,
      { id: assistantMessageId, sender: "ai", text: "", status: "complete" },
    ],
    isTyping: true,
    hasStartedStreaming: false,
  })

  try {
    const createResponse = await fetch(`${API_BASE_URL}/api/chats`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        id: conversationId,
        title: message.trim().slice(0, 80) || "New chat",
      }),
      signal: controller.signal,
    })

    if (!createResponse.ok) {
      const responseText = await createResponse.text()
      throw new Error(responseText || `Could not create chat (${createResponse.status})`)
    }

    const response = await fetch(
      `${API_BASE_URL}/api/chats/${encodeURIComponent(conversationId)}/messages/stream`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ message }),
        signal: controller.signal,
      }
    )

    if (!response.ok) {
      const responseText = await response.text()
      let errorMessage = responseText
      try {
        const body = JSON.parse(responseText) as { detail?: string; error?: string }
        errorMessage = body.detail || body.error || responseText
      } catch {
        // Keep the plain-text response as the error message.
      }
      throw new Error(errorMessage || `Request failed: ${response.status}`)
    }
    if (!response.body) {
      throw new Error("The server returned no response stream.")
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder()

    try {
      while (true) {
        const { done, value } = await reader.read()
        if (done || !isCurrentRequest()) break

        const chunk = decoder.decode(value, { stream: true })
        if (chunk && isCurrentRequest()) {
          publish({ ...snapshot, hasStartedStreaming: true })
          updateMessages((messages) =>
            messages.map((chatMessage) =>
              chatMessage.id === assistantMessageId
                ? { ...chatMessage, text: chatMessage.text + chunk }
                : chatMessage
            )
          )
        }
      }

      const finalChunk = decoder.decode()
      if (finalChunk && isCurrentRequest()) {
        updateMessages((messages) =>
          messages.map((chatMessage) =>
            chatMessage.id === assistantMessageId
              ? { ...chatMessage, text: chatMessage.text + finalChunk }
              : chatMessage
          )
        )
      }
    } finally {
      reader.releaseLock()
    }

    if (
      isCurrentRequest() &&
      !snapshot.messages.find((chatMessage) => chatMessage.id === assistantMessageId)?.text.trim()
    ) {
      updateMessages((messages) =>
        messages.map((chatMessage) =>
          chatMessage.id === assistantMessageId
            ? {
                ...chatMessage,
                text: "The AI service returned an empty response.",
                status: "error",
              }
            : chatMessage
        )
      )
    }
  } catch (error) {
    if (!controller.signal.aborted && isCurrentRequest()) {
      const errorMessage =
        error instanceof Error ? error.message : "Could not reach the server."
      updateMessages((messages) =>
        messages.map((chatMessage) =>
          chatMessage.id === assistantMessageId
            ? {
                ...chatMessage,
                text: chatMessage.text
                  ? `${chatMessage.text}\n\n[Stream interrupted: ${errorMessage}]`
                  : `Sorry, I couldn't get a response. ${errorMessage}`,
                status: "error",
              }
            : chatMessage
        )
      )
    }
  } finally {
    if (activeRequest === controller) {
      activeRequest = null
      activeAssistantMessageId = null
      if (snapshot.conversationId === conversationId) {
        publish({ ...snapshot, isTyping: false, hasStartedStreaming: false })
      }
    }
  }
}

export function stopChatResponse(): void {
  if (!activeRequest) {
    return
  }

  const controller = activeRequest
  const targetMessageId = activeAssistantMessageId
  activeRequest = null
  activeAssistantMessageId = null
  controller.abort()

  publish({
    ...snapshot,
    messages: targetMessageId
      ? snapshot.messages.map((chatMessage) =>
          chatMessage.id === targetMessageId
            ? { ...chatMessage, status: "interrupted" }
            : chatMessage
        )
      : snapshot.messages,
    isTyping: false,
    hasStartedStreaming: false,
  })
}

export function clearChatMessages(): void {
  activeRequest?.abort()
  activeRequest = null
  activeAssistantMessageId = null
  publish({
    conversationId: "",
    messages: [],
    isTyping: false,
    hasStartedStreaming: false,
  })
}