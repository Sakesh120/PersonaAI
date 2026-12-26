# API specification

## Desktop API (Node / Express)

- GET /api/health
- POST /api/chats/:id/messages (non-streaming chat)
- POST /api/chats/:id/messages/stream
- POST /api/documents/upload (UTF-8 text files, max 5 MiB)
- GET /api/documents
- GET /api/documents/:id
- DELETE /api/documents/:id
- POST /api/documents/search
- GET /api/conversations/:id
- POST /api/memory/search (`query`, or legacy `conversationId`)
- GET /api/memory/stats
- GET /api/profile
- POST /api/profile (`category`, `key`, `value`)
- PATCH /api/profile/:id (`value`)
- DELETE /api/profile/:id
- POST /api/tools/execute

## Internal AI Service API (Python / FastAPI)

- GET /api/health
- POST /api/chat
- GET /api/documents
- POST /api/documents/upload
- POST /api/documents/search
- GET /api/conversations/{conversation_id}
- POST /api/memory/search
- POST /api/memory/archive
- POST /api/memory/embed
- POST /api/tools/execute

The Node service owns SQLite persistence and retrieval for conversations, profiles, archive/index records, and text documents. It calls the Python service for chat generation, topic-oriented archive extraction, and local Ollama embeddings. Document ingestion/retrieval is handled by Node and does not depend on the placeholder Python document routes.
