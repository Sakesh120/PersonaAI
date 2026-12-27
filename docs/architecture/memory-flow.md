# Memory flow

```text
Desktop
  -> Node /api/chats/:id/messages[ /stream ]
      -> persist user message in SQLite
      -> learn explicit stable profile preference (when applicable)
      -> contextualize retrieval query with recent messages
      -> retrieve matching profile, archive, and document chunks independently
      -> optionally embed query with local Ollama
      -> call Python /api/chat with per-source optional system messages and recent history
          -> ContextManager counts with active Ollama model and num_ctx
          -> keeps mandatory instructions and current query; budgets optional context/history
          -> Ollama receives the final untruncated messages
      -> persist completed assistant response
      -> at eight-message milestones, persist an archive job before completing the response
      -> generate the archive asynchronously; recover pending/due jobs at server startup
          -> validate the full local-model response
          -> optionally embed topic chunks
          -> transactionally upsert archive and index records
```

## Persistence

- Chats/messages remain in `chats` and `messages`.
- `user_profile` stores the active compact preference record and its evidence/provenance.
- `conversation_archive` stores the detailed topic-oriented summary and source range.
- `memory_index` stores searchable topic metadata, current/superseded state, and optional embedding JSON.
- `documents` and `document_chunks` store local UTF-8 text document passages and optional embeddings, isolated from conversation memory.
- Foreign keys cascade chat deletion into archive/index data and invalidate source-message references safely.

## Retrieval and prompt budgeting

The retrieval query combines the current message and up to four recent messages to resolve short follow-ups. Profile, archive, and document queries are independent; archive results are filtered to current records unless a historical query is detected. Keyword matches work offline. Cosine similarity is added when `OLLAMA_EMBEDDING_MODEL` is available. Selected archive memories carry conversation and source-message provenance, and document results identify their source file and chunk.

The Node API sends profile, archive, and document context in distinct optional system messages. The existing Python `ContextManager` uses the actual active-model tokenizer/preflight to fit the final prompt under its configured context window, generation reserve, and safety margin. It reduces optional context before older history and preserves the mandatory system prompt and current query.

## Known gaps

The inspected repository had no operational ChromaDB instance or document retriever. The Node API now indexes supported UTF-8 text files in the existing SQLite database; PDF and other binary document parsing remain unsupported. Archive generation depends on the configured local chat model and runs on eight-message milestones; durable pending/due jobs are retried at startup. Embedding-based ranking depends on a local embedding model, with keyword search as fallback.
