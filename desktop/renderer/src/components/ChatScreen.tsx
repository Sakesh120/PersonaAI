import { useEffect, useRef, useState, useSyncExternalStore } from "react"
import {
  createChatConversation,
  getChatSnapshot,
  listChatConversations,
  loadChatMessages,
  sendChatMessage,
  setChatMessages,
  stopChatResponse, // NEW (Code 2 feature) - chat-store mein add karna hai
  subscribeToChat,
  type ChatConversation,
} from "../chat-store"

import PersonaLogo from "./PersonaLogo"
import SidebarUserProfile from "./SidebarUserProfile" // NEW (Code 2)

type SpeechRecognitionResultEvent = {
  results: {
    [index: number]: {
      [index: number]: { transcript: string }
    }
  }
}

interface SpeechRecognitionLike {
  continuous: boolean
  interimResults: boolean
  lang: string
  start: () => void
  stop: () => void
  onresult: ((event: SpeechRecognitionResultEvent) => void) | null
  onend: (() => void) | null
  onerror: (() => void) | null
}

type SpeechRecognitionConstructor = new () => SpeechRecognitionLike

interface ChatScreenProps {
  onBackToDashboard: () => void
  onOpenSettings: () => void
  onOpenFiles: () => void
  onOpenTasks: () => void
}

function ChatScreen({
  onBackToDashboard,
  onOpenSettings,
  onOpenFiles,
  onOpenTasks,
}: ChatScreenProps) {
  const [message, setMessage] = useState("")
  const [isListening, setIsListening] = useState(false)
  const [voiceError, setVoiceError] = useState("")
  const [conversationId, setConversationId] = useState("")
  const [conversations, setConversations] = useState<ChatConversation[]>([])
  const [isLoadingConversations, setIsLoadingConversations] = useState(true)
  const [conversationLoadError, setConversationLoadError] = useState("")

  // External store subscription for streaming
  const { messages, isTyping, hasStartedStreaming } = useSyncExternalStore(
    subscribeToChat,
    getChatSnapshot,
    getChatSnapshot
  )

  const recognitionRef = useRef<SpeechRecognitionLike | null>(null)

  // NEW (Code 2): input reference for auto-focus
  const inputRef = useRef<HTMLInputElement | null>(null)
  const conversationRequestRef = useRef(0)

  useEffect(() => {
    let cancelled = false

    const initializeConversations = async () => {
      try {
        let nextConversations = await listChatConversations()
        const savedId = localStorage.getItem("personaAI_conversationId")
        let selected = nextConversations.find((conversation) => conversation.id === savedId)
          ?? nextConversations[0]

        if (!selected) {
          selected = await createChatConversation()
          nextConversations = [selected]
        }

        if (cancelled) return
        setConversations(nextConversations)
        setConversationId(selected.id)
        localStorage.setItem("personaAI_conversationId", selected.id)
        const selectedMessages = await loadChatMessages(selected.id)
        if (!cancelled) setChatMessages(selectedMessages)
      } catch (error) {
        if (!cancelled) {
          setConversationLoadError(
            error instanceof Error ? error.message : "Could not load conversations."
          )
        }
      } finally {
        if (!cancelled) setIsLoadingConversations(false)
      }
    }

    void initializeConversations()
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    return () => {
      recognitionRef.current?.stop()
    }
  }, [])

  // NEW (Code 2): response khatam hone par input pe focus
  useEffect(() => {
    if (!isTyping) {
      requestAnimationFrame(() => {
        inputRef.current?.focus()
      })
    }
  }, [isTyping])

  const handleSendMessage = async () => {
    const trimmedMessage = message.trim()

    if (!trimmedMessage || isTyping || !conversationId) {
      return
    }

    setMessage("")
    await sendChatMessage(trimmedMessage, conversationId)
    try {
      setConversations(await listChatConversations())
    } catch {
      // The persisted chat remains available; keep the current sidebar list.
    }
  }

  // NEW (Code 2): stop response
  const handleStopResponse = () => {
    stopChatResponse()

    requestAnimationFrame(() => {
      inputRef.current?.focus()
    })
  }

  const handleCreateConversation = async () => {
    if (isTyping || isLoadingConversations) return

    const requestId = ++conversationRequestRef.current
    setIsLoadingConversations(true)
    setConversationLoadError("")
    try {
      const conversation = await createChatConversation()
      if (requestId !== conversationRequestRef.current) return
      setConversations((current) => [
        conversation,
        ...current.filter((item) => item.id !== conversation.id),
      ])
      setConversationId(conversation.id)
      localStorage.setItem("personaAI_conversationId", conversation.id)
      setChatMessages([])
      setMessage("")
    } catch (error) {
      setConversationLoadError(
        error instanceof Error ? error.message : "Could not create a conversation."
      )
    } finally {
      if (requestId === conversationRequestRef.current) {
        setIsLoadingConversations(false)
      }
    }
  }

  const handleSelectConversation = async (id: string) => {
    if (isTyping || isLoadingConversations || id === conversationId) return

    const requestId = ++conversationRequestRef.current
    setConversationId(id)
    localStorage.setItem("personaAI_conversationId", id)
    setChatMessages([])
    setIsLoadingConversations(true)
    setConversationLoadError("")
    try {
      const loadedMessages = await loadChatMessages(id)
      if (requestId === conversationRequestRef.current) {
        setChatMessages(loadedMessages)
      }
    } catch (error) {
      if (requestId === conversationRequestRef.current) {
        setConversationLoadError(
          error instanceof Error ? error.message : "Could not load conversation."
        )
      }
    } finally {
      if (requestId === conversationRequestRef.current) {
        setIsLoadingConversations(false)
      }
    }
  }

  const handleKeyDown = (
    event: React.KeyboardEvent<HTMLInputElement>
  ) => {
    if (event.key === "Enter") {
      handleSendMessage()
    }
  }

  const handleMicrophone = () => {
    if (isListening) {
      recognitionRef.current?.stop()
      return
    }

    const speechWindow = window as Window & {
      SpeechRecognition?: SpeechRecognitionConstructor
      webkitSpeechRecognition?: SpeechRecognitionConstructor
    }

    const Recognition =
      speechWindow.SpeechRecognition ??
      speechWindow.webkitSpeechRecognition

    if (!Recognition) {
      setVoiceError("Voice typing is not supported in this app.")
      return
    }

    const recognition = new Recognition()

    recognition.continuous = true
    recognition.interimResults = false
    recognition.lang = "en-US"

    recognition.onresult = (event) => {
      const transcript = Object.values(event.results)
        .map((result) => result[0]?.transcript ?? "")
        .join(" ")

      setMessage((previousMessage) =>
        `${previousMessage} ${transcript}`.trim()
      )
    }

    recognition.onend = () => {
      setIsListening(false)
      recognitionRef.current = null
    }

    recognition.onerror = () => {
      setIsListening(false)
      setVoiceError("Microphone access was not available.")
      recognitionRef.current = null
    }

    setVoiceError("")
    recognitionRef.current = recognition
    setIsListening(true)

    recognition.start()
  }

  return (
    <main className="min-h-screen overflow-hidden bg-[#0B1220] text-slate-50">

      {/* Background Glow */}
      <div className="pointer-events-none fixed inset-0 overflow-hidden">
        <div className="absolute -left-40 -top-40 h-96 w-96 rounded-full bg-blue-600/10 blur-3xl" />
        <div className="absolute right-0 top-1/3 h-96 w-96 rounded-full bg-purple-600/10 blur-3xl" />
        <div className="absolute bottom-0 left-1/3 h-80 w-80 rounded-full bg-cyan-500/5 blur-3xl" />
      </div>

      {/* Sidebar (flex-col added so profile can sit at the bottom) */}
      <aside className="fixed left-0 top-0 z-30 flex h-screen w-64 flex-col border-r border-[#263449] bg-[#111827]/95 p-5 backdrop-blur-xl">

        {/* Logo */}
        <div className="flex items-center gap-3">
          <PersonaLogo size={52} />

          <div className="flex flex-col justify-center">
            <h1 className="text-base font-semibold leading-none tracking-wide">
              PersonaAI
            </h1>

            <p className="mt-1 text-[10px] leading-none tracking-[0.2em] text-gray-500">
              Offline Personal Inteligence Platform
            </p>
          </div>
        </div>

        {/* Navigation */}
        <nav className="mt-10 space-y-2">

          <button
            type="button"
            onClick={onBackToDashboard}
            className="group flex w-full items-center gap-3 rounded-xl px-4 py-3 text-left text-gray-400 transition-all duration-200 hover:bg-white/5 hover:text-white"
          >
            <span className="text-lg transition-transform group-hover:scale-110">⌂</span>
            <span>Home</span>
          </button>

          <button
            type="button"
            className="flex w-full items-center gap-3 rounded-xl border border-sky-500/20 bg-[#162033] px-4 py-3 text-left text-sky-300 shadow-[inset_0_0_0_1px_rgba(56,189,248,0.04)]"
          >
            <span className="text-lg">◉</span>
            <span className="font-medium">AI Chat</span>
            <span className="ml-auto h-1.5 w-1.5 rounded-full bg-blue-400 shadow-[0_0_8px_rgba(96,165,250,0.9)]" />
          </button>

          <button
            type="button"
            onClick={onOpenFiles}
            className="group flex w-full items-center gap-3 rounded-xl px-4 py-3 text-left text-gray-400 transition-all duration-200 hover:bg-white/5 hover:text-white"
          >
            <span className="text-lg transition-transform group-hover:scale-110">▣</span>
            <span>Files</span>
          </button>

          <button
            type="button"
            onClick={onOpenTasks}
            className="group flex w-full items-center gap-3 rounded-xl px-4 py-3 text-left text-gray-400 transition-all duration-200 hover:bg-white/5 hover:text-white"
          >
            <span className="text-lg transition-transform group-hover:scale-110">✓</span>
            <span>Tasks</span>
          </button>

          <button
            type="button"
            onClick={onOpenSettings}
            className="group flex w-full items-center gap-3 rounded-xl px-4 py-3 text-left text-gray-400 transition-all duration-200 hover:bg-white/5 hover:text-white"
          >
            <span className="text-lg transition-transform group-hover:scale-110">⚙</span>
            <span>Settings</span>
          </button>

        </nav>

        <section className="mt-8 flex min-h-0 flex-1 flex-col" aria-label="Conversations">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-[10x] font-semibold tracking-[0.16em] text-gray-500">
              CONVERSATIONS
            </h2>
            <button
              type="button"
              onClick={() => void handleCreateConversation()}
              disabled={isTyping || isLoadingConversations}
              aria-label="Create new conversation"
              title="Create new conversation"
              className="flex h-7 w-7 items-center justify-center rounded-lg border border-[#263449] text-gray-400 transition hover:bg-white/5 hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
            >
              <span aria-hidden="true">+</span>
            </button>
          </div>

          <div className="min-h-0 flex-1 space-y-1 overflow-y-auto pr-1">
            {isLoadingConversations && conversations.length === 0 ? (
              <p className="px-2 py-3 text-xs text-gray-500">Loading conversations...</p>
            ) : conversations.length === 0 ? (
              <p className="px-2 py-3 text-xs text-gray-500">No conversations yet</p>
            ) : (
              conversations.map((conversation) => (
                <button
                  key={conversation.id}
                  type="button"
                  onClick={() => void handleSelectConversation(conversation.id)}
                  disabled={isTyping || isLoadingConversations}
                  aria-current={conversation.id === conversationId ? "page" : undefined}
                  className={`w-full rounded-lg px-3 py-2 text-left transition disabled:cursor-not-allowed disabled:opacity-60 ${
                    conversation.id === conversationId
                      ? "bg-[#162033] text-sky-200"
                      : "text-slate-400 hover:bg-white/[0.04] hover:text-white"
                  }`}
                >
                  <span className="block truncate text-xs font-medium" title={conversation.title}>
                    {conversation.title}
                  </span>
                  <time
                    className="mt-1 block text-[10px] text-gray-500"
                    dateTime={conversation.updated_at}
                  >
                    {new Date(conversation.updated_at).toLocaleString(undefined, {
                      month: "short",
                      day: "numeric",
                      hour: "numeric",
                      minute: "2-digit",
                    })}
                  </time>
                </button>
              ))
            )}
          </div>
          {conversationLoadError && (
            <p className="mt-2 text-xs text-red-300" role="alert">
              {conversationLoadError}
            </p>
          )}
        </section>

        {/* NEW (Code 2): Sidebar User Profile (replaces static bottom card) */}
        <div className="mt-auto border-t border-[#263449] pt-4">
          <SidebarUserProfile
            userName={localStorage.getItem("personaAI_userName") || "User"}
            profileImage={localStorage.getItem("personaAI_profileImage") || null}
            onOpenSettings={onOpenSettings}
            onProfileImageChange={(image) => {
              localStorage.setItem("personaAI_profileImage", image)
              window.dispatchEvent(new Event("personaAI-profile-updated"))
            }}
          />
        </div>

      </aside>

      {/* Main Chat Area (min-w-0 + width from Code 2) */}
      <section className="relative ml-64 flex h-screen w-[calc(100%-16rem)] min-w-0 flex-col">

        {/* Header */}
        <header className="flex shrink-0 items-center justify-between border-b border-[#263449] bg-[#0F172A]/80 px-8 py-5 backdrop-blur-xl">

          <div className="flex items-center gap-4">
            <div className="relative flex h-11 w-11 items-center justify-center rounded-xl border border-blue-400/10 bg-gradient-to-br from-blue-500/15 to-purple-500/10">
              <PersonaLogo size="sm" />
              <span className="absolute -bottom-0.5 -right-0.5 h-2.5 w-2.5 rounded-full border-2 border-[#0B1222] bg-emerald-400" />
            </div>
            <div>
              <h2 className="max-w-[32rem] truncate text-xl font-bold">
                {conversations.find((conversation) => conversation.id === conversationId)?.title || "AI Chat"}
              </h2>
              <div className="mt-1 flex items-center gap-2">
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
                <p className="text-xs text-gray-500">Personal AI Assistant</p>
              </div>
            </div>
          </div>

          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => void handleCreateConversation()}
              disabled={isTyping || isLoadingConversations}
              className="rounded-xl border border-[#263449] bg-[#111827] px-4 py-2.5 text-sm text-slate-300 transition-all duration-200 hover:bg-[#162033] hover:text-white disabled:cursor-not-allowed disabled:opacity-40"
            >
              New Chat
            </button>
            <button
              type="button"
              onClick={onBackToDashboard}
              className="rounded-xl border border-[#263449] bg-[#111827] px-4 py-2.5 text-sm text-slate-300 transition-all duration-200 hover:bg-[#162033] hover:text-white"
            >
              ← Dashboard
            </button>
          </div>

        </header>

        {/* Messages Container (min-h-0 added from Code 2 for proper scrolling) */}
        <div className="min-h-0 flex-1 overflow-y-auto px-8 py-8">

          {conversationLoadError && (
            <p className="mx-auto mb-4 max-w-4xl text-sm text-red-300" role="alert">
              {conversationLoadError}
            </p>
          )}

          {isLoadingConversations ? (
            <div className="flex h-full items-center justify-center text-sm text-slate-500">
              Loading conversation...
            </div>
          ) : messages.length === 0 && !isTyping ? (
            <div className="flex h-full items-center justify-center">
              <div className="text-center">
                <h1 className="text-3xl font-semibold tracking-tight text-slate-100">
                  Hello, how can I help you?
                </h1>
                <p className="mt-3 text-sm text-slate-500">
                  Start a conversation with PersonaAI
                </p>
              </div>
            </div>
          ) : (
            <div className="mx-auto max-w-4xl space-y-6">

              {messages.map((chatMessage) => (
                <div
                  key={chatMessage.id}
                  className={
                    chatMessage.sender === "user"
                      ? "flex justify-end"
                      : "flex items-start gap-3"
                  }
                >

                  {/* AI Avatar */}
                  {chatMessage.sender === "ai" && (
                    <div className="shrink-0">
                      <PersonaLogo size="sm" />
                    </div>
                  )}

                  {/* Message Bubble */}
                  <div
                    className={
                      chatMessage.sender === "user"
                        ? "max-w-xl rounded-2xl rounded-tr-md bg-[#2563EB] px-5 py-4 shadow-[0_10px_22px_rgba(37,99,235,0.18)]"
                        : "max-w-xl rounded-2xl rounded-tl-md border border-[#263449] bg-[#111827] px-5 py-4 shadow-[0_10px_22px_rgba(15,23,42,0.18)]"
                    }
                  >
                    {/* Inline Typing Indicator */}
                    {chatMessage.sender === "ai" &&
                    !chatMessage.text &&
                    isTyping &&
                    !hasStartedStreaming ? (
                      <div className="flex items-center gap-1.5" aria-label="Assistant is responding">
                        <span className="h-2 w-2 animate-bounce rounded-full bg-blue-400" />
                        <span className="h-2 w-2 animate-bounce rounded-full bg-blue-400 [animation-delay:150ms]" />
                        <span className="h-2 w-2 animate-bounce rounded-full bg-purple-400 [animation-delay:300ms]" />
                      </div>
                    ) : (
                      <p
                        className={
                          chatMessage.sender === "user"
                            ? "text-sm leading-6 text-white"
                            : "text-sm leading-6 text-gray-300"
                        }
                      >
                        {chatMessage.text}
                      </p>
                    )}
                  </div>

                </div>
              ))}

            </div>
          )}
        </div>

        {/* Input Area */}
        <div className="shrink-0 border-t border-[#263449] bg-[#0F172A]/90 px-8 py-5 backdrop-blur-xl">

          <div className="mx-auto max-w-4xl">

            <div className="rounded-2xl border border-[#263449] bg-[#0F172A] p-2 shadow-[0_12px_30px_rgba(15,23,42,0.18)] transition-all duration-200 focus-within:border-sky-400/30 focus-within:shadow-[0_10px_25px_rgba(56,189,248,0.08)]">

              <div className="flex items-center gap-2">

                {/* Input (ref added from Code 2) */}
                <input
                  ref={inputRef}
                  type="text"
                  value={message}
                  onChange={(event) => setMessage(event.target.value)}
                  onKeyDown={handleKeyDown}
                  placeholder="Ask PersonaAI anything..."
                  className="flex-1 bg-transparent px-4 py-3 text-sm text-slate-50 outline-none placeholder:text-slate-500"
                />

                {/* Microphone */}
                <button
                  type="button"
                  onClick={handleMicrophone}
                  aria-label={isListening ? "Stop voice typing" : "Start voice typing"}
                  title={isListening ? "Stop voice typing" : "Start voice typing"}
                  className={`flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border transition-all duration-200 ${
                    isListening
                      ? "border-red-400/40 bg-red-500/15 text-red-300 shadow-[0_0_15px_rgba(248,113,113,0.15)]"
                      : "border-white/10 bg-white/[0.04] text-gray-400 hover:bg-white/[0.08] hover:text-white"
                  }`}
                >
                  {isListening ? (
                    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" className="h-5 w-5">
                      <rect x="7" y="7" width="10" height="10" rx="2" fill="currentColor" />
                    </svg>
                  ) : (
                    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" className="h-5 w-5" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
                      <rect x="9" y="3" width="6" height="12" rx="3" />
                      <path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 18v3m-4 0h8" />
                    </svg>
                  )}
                </button>

                {/* Send / Stop (Stop button NEW from Code 2, Send is Code 1) */}
                {isTyping ? (
                  <button
                    type="button"
                    onClick={handleStopResponse}
                    aria-label="Stop response"
                    title="Stop response"
                    className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-red-500 text-white transition-all duration-200 hover:bg-red-600"
                  >
                    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" className="h-5 w-5">
                      <rect x="7" y="7" width="10" height="10" rx="2" fill="currentColor" />
                    </svg>
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleSendMessage}
                    disabled={!message.trim()}
                    aria-label="Send message"
                    title="Send message"
                    className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-gradient-to-r from-blue-500 to-purple-500 text-white shadow-[0_0_20px_rgba(99,102,241,0.25)] transition-all duration-200 hover:scale-105 hover:shadow-[0_0_25px_rgba(99,102,241,0.35)] disabled:cursor-not-allowed disabled:opacity-30 disabled:hover:scale-100"
                  >
                    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" className="h-5 w-5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <path d="M12 19V5m-7 7 7-7 7 7" />
                    </svg>
                  </button>
                )}

              </div>

            </div>

            {voiceError && (
              <p className="mt-2 text-xs text-red-300">
                {voiceError}
              </p>
            )}

            <p className="mt-2 text-center text-[11px] text-gray-600">
              Press Enter to send • Use the microphone for voice typing
            </p>

          </div>

        </div>

      </section>

    </main>
  )
}

export default ChatScreen