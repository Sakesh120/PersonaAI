export interface ChatMessage {
  id: number | string
  sender: "user" | "ai"
  text: string
}

export interface ChatConversation {
  id: string
  title: string
  created_at: string
  updated_at: string
}

interface ChatSnapshot {
  messages: ChatMessage[]
  isTyping: boolean
  hasStartedStreaming: boolean
}

const listeners = new Set<() => void>()
let activeRequest: AbortController | null = null

let snapshot: ChatSnapshot = {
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

export async function listChatConversations(): Promise<ChatConversation[]> {
  const response = await fetch("http://127.0.0.1:3001/api/chats")
  if (!response.ok) {
    throw new Error(`Could not load conversations (${response.status})`)
  }
  return response.json() as Promise<ChatConversation[]>
}

export async function createChatConversation(): Promise<ChatConversation> {
  const response = await fetch("http://127.0.0.1:3001/api/chats", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: crypto.randomUUID(), title: "New chat" }),
  })
  if (!response.ok) {
    throw new Error(`Could not create conversation (${response.status})`)
  }
  return response.json() as Promise<ChatConversation>
}

export async function loadChatMessages(conversationId: string): Promise<ChatMessage[]> {
  const response = await fetch(
    `http://127.0.0.1:3001/api/chats/${encodeURIComponent(conversationId)}/messages`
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
    }))
}

export function setChatMessages(messages: ChatMessage[]): void {
  publish({ ...snapshot, messages })
}

export async function sendChatMessage(message: string, conversationId: string): Promise<void> {
  if (snapshot.isTyping) return

  const userMessage: ChatMessage = {
    id: crypto.randomUUID(),
    sender: "user",
    text: message,
  }
  const assistantMessageId = crypto.randomUUID()
  const controller = new AbortController()
  activeRequest = controller

  publish({
    messages: [
      ...snapshot.messages,
      userMessage,
      { id: assistantMessageId, sender: "ai", text: "" },
    ],
    isTyping: true,
    hasStartedStreaming: false,
  })

  try {
    const createResponse = await fetch("http://127.0.0.1:3001/api/chats", {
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
      `http://127.0.0.1:3001/api/chats/${encodeURIComponent(conversationId)}/messages/stream`,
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

    while (true) {
      const { done, value } = await reader.read()
      if (done) break

      const chunk = decoder.decode(value, { stream: true })
      if (chunk) {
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
    if (finalChunk) {
      updateMessages((messages) =>
        messages.map((chatMessage) =>
          chatMessage.id === assistantMessageId
            ? { ...chatMessage, text: chatMessage.text + finalChunk }
            : chatMessage
        )
      )
    }

    if (!snapshot.messages.find((chatMessage) => chatMessage.id === assistantMessageId)?.text) {
      updateMessages((messages) =>
        messages.map((chatMessage) =>
          chatMessage.id === assistantMessageId
            ? { ...chatMessage, text: "The AI service returned an empty response." }
            : chatMessage
        )
      )
    }
  } catch (error) {
    if (!controller.signal.aborted) {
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
              }
            : chatMessage
        )
      )
    }
  } finally {
    if (activeRequest === controller) {
      activeRequest = null
      publish({ ...snapshot, isTyping: false, hasStartedStreaming: false })
    }
  }
}

export function stopChatResponse(): void {
  if (!activeRequest) {
    return
  }

  const controller = activeRequest
  activeRequest = null
  controller.abort()

  publish({
    ...snapshot,
    isTyping: false,
    hasStartedStreaming: false,
  })
}

export function clearChatMessages(): void {
  activeRequest?.abort()
  activeRequest = null
  publish({
    messages: [],
    isTyping: false,
    hasStartedStreaming: false,
  })
}