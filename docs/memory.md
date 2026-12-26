# Selective memory

## Runtime flow

The Node API owns the existing `personaai.sqlite` database and remains the source of truth for chats and messages. For each chat request, it builds a retrieval query from the current message and up to four recent messages, selects relevant profile entries and historical archive chunks, then sends each selected source as its own optional system message to the Python AI service. The Python `ContextManager` preserves its active-model token counting, generation reserve, safety margin, and overflow handling when selecting optional context and recent verbatim history.

The current query and mandatory system prompt are never discarded to make room for memory. Optional context is reduced before older history. Local document passages have a separate retrieval and prompt section from profile and conversation memory.

## User profile

`user_profile` stores one active value per category/key with confidence, evidence, message provenance, and timestamps. Chat messages are only learned automatically when they match an explicit, stable preference pattern; temporary statements are excluded. Explicit updates replace the active value rather than accumulating duplicates. Users can inspect and edit the profile under Settings, or use:

- `GET /api/profile`
- `POST /api/profile`
- `PATCH /api/profile/:id`
- `DELETE /api/profile/:id`

Profile retrieval uses the current and recent conversational query, and only matching entries are passed to chat. Profile rows are local to the application database.

## Conversation archive and index

After each completed eight-message milestone, the Node API asks the configured local Ollama model to extract independently retrievable topics from the conversation. The response is validated before any archive write. A valid topic chunk records a stable ID, parent conversation, summary, facts, decisions, reasoning, constraints, unresolved questions, source-message range, revision, and timestamps. A failed or invalid generation leaves the previous valid archive untouched.

`conversation_archive` is the canonical historical knowledge store. `memory_index` contains a compact topic/description/keyword record, a current/superseded state, and an optional local embedding. Foreign keys keep index references resolvable and cascade chat deletion. Revisions update the same conversation/topic record rather than duplicating it.

Index search combines normalized keyword matching with cosine similarity when local Ollama embeddings are available. Embeddings use `OLLAMA_EMBEDDING_MODEL` (default `nomic-embed-text`) through the local Ollama `/api/embed` endpoint; an unavailable embedding model is logged and keyword retrieval remains available. Superseded records are excluded unless the query asks about earlier or historical decisions. Search results include source conversation and message-range provenance.

Document uploads accept UTF-8 text-based formats and are stored in the same local SQLite database using separate `documents` and `document_chunks` tables. Paragraphs are grouped into searchable passages. Document retrieval combines keyword matching with optional Ollama embeddings and does not search conversation-memory records. Deleting a document cascades to its chunks. Binary formats such as PDF are not currently parsed.

Useful inspection endpoints:

- `POST /api/memory/search` with `{ "query": "..." }` (or legacy `{ "conversationId": "..." }`)
- `GET /api/conversations/:id`
- `GET /api/memory/stats`
- `POST /api/documents/search`

## Existing capabilities and limitations

- Conversation persistence and recent-history forwarding predate this change and remain in the Node/SQLite path.
- The Python context allocator and Ollama preflight/token counter predate this change; the retrieved profile and archive are now passed into that path as separately trimmable system messages.
- Archive generation and retrieval are local-first and introduce no hosted service or second database.
- The repository did not contain an active ChromaDB collection or functioning external-document retriever. A local text-document indexing and retrieval path is now connected at the Node/SQLite boundary; the legacy Python document endpoints remain unused placeholders.
- The profile update heuristic intentionally handles clear explicit preference phrasing only; it is not a general personal-fact extractor.
- Archive updates are attempted at eight-message milestones, not continuously after every message. The local embedding model must be installed for semantic search; exact keyword retrieval works without it.
- The repository's Notion workspace was not available to this implementation, so these checked-in docs are the maintained architecture reference.
