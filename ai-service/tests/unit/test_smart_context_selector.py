from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app import main
from app.services import ollama_client
from app.services.context_manager import CONTEXT_SAFETY_MARGIN, ContextManager
from app.services.smart_context_selector import (
    SmartContextConfig,
    SmartContextSelector,
)
from app.services.token_estimator import ApproximateTokenEstimator


SYSTEM_PROMPT = "You are PersonaAI, a helpful local AI assistant."


class SmartContextSelectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.selector = SmartContextSelector()
        self.estimator = ApproximateTokenEstimator()
        self.context_manager = ContextManager(token_estimator=self.estimator)

    # 1. Simple question with one relevant document chunk
    def test_01_simple_question_single_relevant_document(self) -> None:
        candidates = [
            {
                "id": "document:c1",
                "sourceType": "document_rag",
                "content": "PersonaAI stores conversations locally in a SQLite database file.",
                "sourceId": "doc-1",
                "sourceName": "architecture.md",
                "retrievalScore": 2.0,
                "position": 0,
                "metadata": {"documentId": "doc-1", "name": "architecture.md", "chunkId": "c1", "chunkIndex": 0},
            }
        ]
        result = self.selector.select(
            query="Where does PersonaAI store conversations?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        self.assertEqual(result.diagnostics.selected_count, 1)
        self.assertEqual(result.diagnostics.rejected_irrelevant_count, 0)
        doc_msg = next(m for m in result.messages if "Document Rag:" in m["content"])
        self.assertIn("architecture.md", doc_msg["content"])
        self.assertIn("SQLite database", doc_msg["content"])
        self.assertNotIn("Document ID:", doc_msg["content"])
        self.assertNotIn("chunk ID:", doc_msg["content"])

    # 2. Multiple sources containing complementary information
    def test_02_multiple_sources_complementary_information(self) -> None:
        candidates = [
            {
                "id": "profile:p1",
                "sourceType": "user_profile",
                "content": "- communication: Prefer concise bullet points when explaining architecture.",
                "sourceId": "p1",
                "sourceName": "communication",
                "retrievalScore": 1.0,
                "metadata": {"category": "communication", "key": "communication"},
            },
            {
                "id": "archive:a1",
                "sourceType": "conversation_archive",
                "content": "- Topic: Database choice\n  Status: current\n  We selected SQLite to keep the app offline-first.\n  Decision: Use SQLite (Reason: Zero external server required.)\n  Provenance: conversation conv-1, messages 0-3",
                "sourceId": "conv-1",
                "sourceName": "Database choice",
                "retrievalScore": 3.0,
                "position": 0,
                "metadata": {"topic": "Database choice", "status": "current", "provenance": {"conversationId": "conv-1", "sourceStartIndex": 0, "sourceEndIndex": 3}},
            },
            {
                "id": "document:d1",
                "sourceType": "document_rag",
                "content": "The schema applies migrations v1 through v4 on startup with foreign key cascades enabled.",
                "sourceId": "doc-db",
                "sourceName": "schema-notes.md",
                "retrievalScore": 2.5,
                "position": 0,
                "metadata": {"documentId": "doc-db", "name": "schema-notes.md", "chunkId": "d1", "chunkIndex": 0},
            },
        ]
        result = self.selector.select(
            query="Explain the database architecture and migrations concisely.",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        selected_types = {c.source_type for c in result.selected_candidates}
        self.assertEqual(selected_types, {"user_profile", "conversation_archive", "document_rag"})
        instruction = next(
            m for m in result.messages
            if m["content"].startswith("Retrieved Context:\n")
        )
        self.assertEqual(
            instruction["content"],
            "Retrieved Context:\n"
            "Relevant information from previous conversations or stored memory may be provided below. "
            "Use it naturally as part of your available knowledge. "
            "Do not claim you cannot access previous conversations when relevant memories are provided. "
            "Do not mention internal retrieval details, message numbers, chunk IDs, or database sources. "
            "If information is missing, acknowledge the limitation rather than inventing it.",
        )
        memory_msg = next(
            m for m in result.messages
            if m["content"].startswith("Conversation Memory:")
        )
        self.assertNotIn("Provenance:", memory_msg["content"])
        self.assertNotIn("messages 0-3", memory_msg["content"])
        self.assertNotIn("conv-1", memory_msg["content"])

    # 3. Exact duplicate content across document and archive sources
    def test_03_exact_duplicate_across_document_and_archive(self) -> None:
        shared_fact = "SQLite WAL mode allows concurrent reads while writes serialize safely."
        candidates = [
            {
                "id": "archive:a1",
                "sourceType": "conversation_archive",
                "content": shared_fact,
                "sourceId": "conv-1",
                "sourceName": "SQLite WAL",
                "retrievalScore": 2.0,
                "position": 0,
            },
            {
                "id": "document:d1",
                "sourceType": "document_rag",
                "content": shared_fact,
                "sourceId": "doc-1",
                "sourceName": "sqlite-notes.md",
                "retrievalScore": 2.0,
                "position": 0,
                "metadata": {"documentId": "doc-1", "name": "sqlite-notes.md", "chunkId": "d1", "chunkIndex": 0},
            },
        ]
        result = self.selector.select(
            query="How does SQLite WAL mode handle reads and writes?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        self.assertEqual(result.diagnostics.duplicates_removed_count, 1)
        self.assertEqual(result.diagnostics.selected_count, 1)
        # Prefer document_rag as primary grounding source
        self.assertEqual(result.selected_candidates[0].candidate_id, "document:d1")
        rejected = next(c for c in result.all_candidates if c.candidate_id == "archive:a1")
        self.assertEqual(rejected.duplicate_of, "document:d1")
        self.assertEqual(rejected.decision_reason, "rejected_exact_duplicate")

    # 4. Near-duplicate overlapping passages
    def test_04_near_duplicate_overlapping_passages(self) -> None:
        candidates = [
            {
                "id": "document:d1",
                "sourceType": "document_rag",
                "content": "PersonaAI runs Qwen3.5 locally on Ollama with a configured context window and response reserve.",
                "sourceId": "doc-1",
                "sourceName": "runtime.md",
                "retrievalScore": 3.0,
                "position": 0,
                "metadata": {"documentId": "doc-1", "name": "runtime.md", "chunkId": "d1", "chunkIndex": 0},
            },
            {
                "id": "document:d2",
                "sourceType": "document_rag",
                "content": "PersonaAI runs Qwen3.5 locally on Ollama using a configured context window and response reserve.",
                "sourceId": "doc-2",
                "sourceName": "runtime-copy.md",
                "retrievalScore": 1.5,
                "position": 0,
                "metadata": {"documentId": "doc-2", "name": "runtime-copy.md", "chunkId": "d2", "chunkIndex": 0},
            },
        ]
        result = self.selector.select(
            query="How does PersonaAI run Qwen3.5 context window?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        self.assertEqual(result.diagnostics.duplicates_removed_count, 1)
        self.assertEqual(len([c for c in result.selected_candidates if c.source_type == "document_rag"]), 1)
        self.assertEqual(result.selected_candidates[0].candidate_id, "document:d1")

    # 5. Irrelevant retrieved chunks
    def test_05_rejects_irrelevant_chunks_but_keeps_semantic_hits(self) -> None:
        candidates = [
            {
                "id": "document:relevant",
                "sourceType": "document_rag",
                "content": "The Ollama timeout defaults to 120 seconds for regular chat requests.",
                "sourceId": "doc-1",
                "sourceName": "config.md",
                "retrievalScore": 2.0,
                "position": 0,
                "metadata": {"documentId": "doc-1", "name": "config.md", "chunkId": "relevant", "chunkIndex": 0},
            },
            {
                "id": "document:irrelevant",
                "sourceType": "document_rag",
                "content": "Alpine wildflowers bloom briefly during the short mountain summer above timberline.",
                "sourceId": "doc-2",
                "sourceName": "botany.txt",
                "retrievalScore": 0.1,
                "semanticSimilarity": 0.05,
                "position": 0,
                "metadata": {"documentId": "doc-2", "name": "botany.txt", "chunkId": "irrelevant", "chunkIndex": 0},
            },
            {
                "id": "document:semantic",
                "sourceType": "document_rag",
                "content": "If the local daemon hangs while generating, the client aborts after the configured deadline.",
                "sourceId": "doc-3",
                "sourceName": "reliability.md",
                "retrievalScore": 2.1,
                "semanticSimilarity": 0.72,  # Low lexical overlap, high semantic relevance!
                "position": 0,
                "metadata": {"documentId": "doc-3", "name": "reliability.md", "chunkId": "semantic", "chunkIndex": 0},
            },
        ]
        result = self.selector.select(
            query="What is the Ollama request timeout?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        selected_ids = {c.candidate_id for c in result.selected_candidates}
        self.assertIn("document:relevant", selected_ids)
        self.assertIn("document:semantic", selected_ids)
        self.assertNotIn("document:irrelevant", selected_ids)
        self.assertEqual(result.diagnostics.rejected_irrelevant_count, 1)

    # 6. Multi-passage complementary evidence query
    def test_06_multi_passage_query_selects_complementary_passages(self) -> None:
        candidates = [
            {
                "id": "document:auth-1",
                "sourceType": "document_rag",
                "content": "Authentication uses signed session tokens stored locally with strict expiry windows.",
                "sourceId": "doc-auth",
                "sourceName": "security.md",
                "retrievalScore": 3.0,
                "position": 0,
                "metadata": {"documentId": "doc-auth", "name": "security.md", "chunkId": "auth-1", "chunkIndex": 0},
            },
            {
                "id": "document:auth-2",
                "sourceType": "document_rag",
                "content": "Authentication relies on signed session tokens kept locally and expiring cleanly.",
                "sourceId": "doc-auth-dup",
                "sourceName": "security-old.md",
                "retrievalScore": 2.8,
                "position": 0,
                "metadata": {"documentId": "doc-auth-dup", "name": "security-old.md", "chunkId": "auth-2", "chunkIndex": 0},
            },
            {
                "id": "document:backup",
                "sourceType": "document_rag",
                "content": "Encrypted backups are written weekly to the user-selected external directory without cloud uploads.",
                "sourceId": "doc-backup",
                "sourceName": "backups.md",
                "retrievalScore": 1.6,
                "position": 0,
                "metadata": {"documentId": "doc-backup", "name": "backups.md", "chunkId": "backup", "chunkIndex": 0},
            },
        ]
        result = self.selector.select(
            query="How do authentication and backups work together?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        selected_ids = {c.candidate_id for c in result.selected_candidates}
        self.assertIn("document:auth-1", selected_ids)
        self.assertIn("document:backup", selected_ids)

    # 7. Long conversation history with important recent context
    def test_07_long_conversation_history_retains_recent_and_relevant_turns(self) -> None:
        candidates = []
        for idx in range(0, 20, 2):
            topic = "weather forecast" if idx != 4 else "PostgreSQL migration budget"
            candidates.append({
                "id": f"history:u{idx}",
                "sourceType": "conversation_history",
                "role": "user",
                "content": f"Question {idx}: let us talk about {topic}.",
                "sourceId": "conv-long",
                "position": idx,
            })
            candidates.append({
                "id": f"history:a{idx + 1}",
                "sourceType": "conversation_history",
                "role": "assistant",
                "content": f"Answer {idx + 1}: details regarding {topic}.",
                "sourceId": "conv-long",
                "position": idx + 1,
            })

        result = self.selector.select(
            query="What did we discuss about the PostgreSQL migration budget?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        selected_history = [c for c in result.selected_candidates if c.source_type == "conversation_history"]
        selected_ids = {c.candidate_id for c in selected_history}
        # Recent turns preserved
        self.assertIn("history:u18", selected_ids)
        self.assertIn("history:a19", selected_ids)
        # Older relevant Q/A pair preserved together
        self.assertIn("history:u4", selected_ids)
        self.assertIn("history:a5", selected_ids)
        # Compacted below all 20 messages
        self.assertLess(len(selected_history), 20)
        # Chronological order maintained
        positions = [c.position for c in selected_history]
        self.assertEqual(positions, sorted(positions))

    # 8. User/assistant message relationship preservation
    def test_08_preserves_question_answer_pairing(self) -> None:
        candidates = [
            {"id": "h0", "sourceType": "conversation_history", "role": "user", "content": "What port does FastAPI bind?", "position": 0},
            {"id": "h1", "sourceType": "conversation_history", "role": "assistant", "content": "It binds to 8000 by default.", "position": 1},
            {"id": "h2", "sourceType": "conversation_history", "role": "user", "content": "Nice weather today.", "position": 2},
            {"id": "h3", "sourceType": "conversation_history", "role": "assistant", "content": "Yes, sunny!", "position": 3},
            {"id": "h4", "sourceType": "conversation_history", "role": "user", "content": "Let us review docs.", "position": 4},
            {"id": "h5", "sourceType": "conversation_history", "role": "assistant", "content": "Sure, share what you need.", "position": 5},
            {"id": "h6", "sourceType": "conversation_history", "role": "user", "content": "Check startup.", "position": 6},
            {"id": "h7", "sourceType": "conversation_history", "role": "assistant", "content": "Startup runs migrations.", "position": 7},
            {"id": "h8", "sourceType": "conversation_history", "role": "user", "content": "Any errors?", "position": 8},
            {"id": "h9", "sourceType": "conversation_history", "role": "assistant", "content": "None reported.", "position": 9},
            {"id": "h10", "sourceType": "conversation_history", "role": "user", "content": "Great.", "position": 10},
            {"id": "h11", "sourceType": "conversation_history", "role": "assistant", "content": "Happy to help.", "position": 11},
            {"id": "h12", "sourceType": "conversation_history", "role": "user", "content": "One more thing.", "position": 12},
            {"id": "h13", "sourceType": "conversation_history", "role": "assistant", "content": "Go ahead.", "position": 13},
        ]
        # Notice the assistant message "It binds to 8000 by default." lacks the word "FastAPI" —
        # pairing ensures selecting for "FastAPI" keeps BOTH h0 and h1 together.
        result = self.selector.select(
            query="Remind me about FastAPI.",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        ids = {c.candidate_id for c in result.selected_candidates if c.source_type == "conversation_history"}
        self.assertIn("h0", ids)
        self.assertIn("h1", ids)

    # 9. Summary and recent-history overlap
    def test_09_suppresses_archive_overlapping_recent_history(self) -> None:
        candidates = [
            {
                "id": "h0",
                "sourceType": "conversation_history",
                "role": "user",
                "content": "Should we use SQLite for local persistence?",
                "sourceId": "conv-1",
                "position": 0,
            },
            {
                "id": "h1",
                "sourceType": "conversation_history",
                "role": "assistant",
                "content": "Yes, SQLite keeps persistence local without requiring a cloud server.",
                "sourceId": "conv-1",
                "position": 1,
            },
            {
                "id": "archive:overlap",
                "sourceType": "conversation_archive",
                "content": "- Topic: Local persistence\n  Status: current\n  We decided to use SQLite for local persistence without requiring a cloud server.\n  Provenance: conversation conv-1, messages 0-1",
                "sourceId": "conv-1",
                "sourceName": "Local persistence",
                "retrievalScore": 3.0,
                "position": 0,
                "metadata": {"provenance": {"conversationId": "conv-1", "sourceStartIndex": 0, "sourceEndIndex": 1}},
            },
            {
                "id": "archive:distinct",
                "sourceType": "conversation_archive",
                "content": "- Topic: Retry policy\n  Status: current\n  Archive jobs retry up to 3 times with exponential backoff on transient failures.\n  Provenance: conversation conv-old, messages 4-7",
                "sourceId": "conv-old",
                "sourceName": "Retry policy",
                "retrievalScore": 2.0,
                "position": 4,
                "metadata": {"provenance": {"conversationId": "conv-old", "sourceStartIndex": 4, "sourceEndIndex": 7}},
            },
        ]
        result = self.selector.select(
            query="How do local persistence and archive retry policy work?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        selected_ids = {c.candidate_id for c in result.selected_candidates}
        self.assertNotIn("archive:overlap", selected_ids)
        self.assertIn("archive:distinct", selected_ids)
        self.assertEqual(result.diagnostics.overlap_with_history_removed_count, 1)

    # 10. Oversized candidate requiring safe trimming
    def test_10_oversized_candidate_safe_trimming(self) -> None:
        filler = " ".join(
            f"Unrelated background paragraph sentence {i} describes routine office scheduling and cafeteria menus."
            for i in range(18)
        )
        key_fact = (
            "The ContextManager enforces a 32-token safety margin and must never truncate the current user query. "
            "However, it will trim optional context lines first if input tokens exceed the available budget."
        )
        doc_text = f"{filler} {key_fact} {filler}"
        candidates = [
            {
                "id": "document:big",
                "sourceType": "document_rag",
                "content": doc_text,
                "sourceId": "doc-big",
                "sourceName": "context-spec.md",
                "retrievalScore": 3.0,
                "position": 0,
                "metadata": {"documentId": "doc-big", "name": "context-spec.md", "chunkId": "big", "chunkIndex": 0},
            }
        ]
        result = self.selector.select(
            query="What safety margin does ContextManager enforce?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        selected = result.selected_candidates[0]
        self.assertTrue(selected.was_trimmed)
        self.assertGreater(result.diagnostics.trimmed_count, 0)
        # Original content is NOT mutated!
        self.assertEqual(selected.content, doc_text)
        effective = selected.effective_content()
        self.assertLess(len(effective), len(doc_text))
        self.assertIn("32-token safety margin", effective)
        self.assertIn("must never truncate", effective)
        self.assertIn("However, it will trim optional context lines", effective)
        # Attribution header retained in assembled message
        doc_msg = next(m for m in result.messages if "Document Rag:" in m["content"])
        self.assertIn("context-spec.md", doc_msg["content"])

    # 11. Important negations, numbers and qualifiers preserved (never wrongly deduplicated!)
    def test_11_preserves_negations_numbers_and_qualifiers(self) -> None:
        candidates = [
            {
                "id": "document:pos",
                "sourceType": "document_rag",
                "content": "Streaming retries are enabled with a maximum of 3 attempts.",
                "sourceId": "doc-1",
                "sourceName": "retry-a.md",
                "retrievalScore": 2.0,
                "position": 0,
                "metadata": {"documentId": "doc-1", "name": "retry-a.md", "chunkId": "pos", "chunkIndex": 0},
            },
            {
                "id": "document:neg",
                "sourceType": "document_rag",
                "content": "Streaming retries are not enabled for non-idempotent write endpoints.",
                "sourceId": "doc-2",
                "sourceName": "retry-b.md",
                "retrievalScore": 2.0,
                "position": 0,
                "metadata": {"documentId": "doc-2", "name": "retry-b.md", "chunkId": "neg", "chunkIndex": 0},
            },
            {
                "id": "document:num",
                "sourceType": "document_rag",
                "content": "Streaming retries are enabled with a maximum of 5 attempts.",
                "sourceId": "doc-3",
                "sourceName": "retry-c.md",
                "retrievalScore": 2.0,
                "position": 0,
                "metadata": {"documentId": "doc-3", "name": "retry-c.md", "chunkId": "num", "chunkIndex": 0},
            },
        ]
        result = self.selector.select(
            query="How do streaming retries work and how many attempts are allowed?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        self.assertEqual(result.diagnostics.duplicates_removed_count, 0)
        self.assertEqual(result.diagnostics.selected_count, 3)

    # 12. Empty retrieval results
    def test_12_empty_retrieval_results(self) -> None:
        result = self.selector.select(
            query="Hello PersonaAI!",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=[],
            legacy_history=[],
            legacy_context=None,
            token_estimator=self.estimator,
        )
        self.assertEqual(result.diagnostics.selected_count, 0)
        self.assertEqual(
            result.messages,
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "Hello PersonaAI!"},
            ],
        )

    def test_historical_assistant_denials_are_removed_when_archive_memory_is_selected(self) -> None:
        candidates = [
            {
                "id": "archive:strategy",
                "sourceType": "conversation_archive",
                "content": (
                    "- Topic: Learning strategy\n"
                    "  Status: current\n"
                    "  I don't have access to your personal chat history or past conversations outside "
                    "of this current session. My memory is limited strictly to the context provided "
                    "within this specific conversation thread.\n"
                    "  The learning strategy uses problem-driven, reasoning-focused explanations.\n"
                    "  Provenance: conversation conv-old, messages 0-3"
                ),
                "sourceId": "conv-old",
                "sourceName": "Learning strategy",
                "retrievalScore": 3.0,
                "position": 0,
                "metadata": {
                    "provenance": {
                        "conversationId": "conv-old",
                        "sourceStartIndex": 0,
                        "sourceEndIndex": 3,
                    }
                },
            },
            {
                "id": "history:user",
                "sourceType": "conversation_history",
                "role": "user",
                "content": "what do you remember from our last conversation",
                "position": 0,
            },
            {
                "id": "history:denial",
                "sourceType": "conversation_history",
                "role": "assistant",
                "content": (
                    "I don't have any memories of our previous conversations right now. "
                    "Each chat session starts fresh for me."
                ),
                "position": 1,
            },
        ]
        result = self.selector.select(
            query="do you remember the learning strategy",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        memory_message = next(
            m for m in result.messages
            if m["content"].startswith("Conversation Memory:")
        )
        self.assertNotIn("I don't have access", memory_message["content"])
        self.assertIn("problem-driven, reasoning-focused", memory_message["content"])
        self.assertFalse(
            any(
                m["role"] == "assistant"
                and "I don't have any memories" in m["content"]
                for m in result.messages
            )
        )

    # 13. Mandatory current-query preservation (never dropped or duplicated)
    def test_13_current_query_preserved_and_not_duplicated(self) -> None:
        current_query = "Explain exact query preservation without cutting this long question."
        candidates = [
            {
                "id": "h0",
                "sourceType": "conversation_history",
                "role": "user",
                "content": current_query,
                "position": 0,
            }
        ]
        result = self.selector.select(
            query=current_query,
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        self.assertEqual(result.messages[-1], {"role": "user", "content": current_query})
        user_messages = [m for m in result.messages if m["role"] == "user"]
        self.assertEqual(len(user_messages), 1)

    # 14. Candidate-pool limits and performance bounds
    def test_14_pool_limits_and_fast_runtime(self) -> None:
        candidates = [
            {
                "id": f"document:d{i}",
                "sourceType": "document_rag",
                "content": f"Document passage {i} discusses SQLite indexing, caching strategies, and performance tuning.",
                "sourceId": f"doc-{i}",
                "sourceName": f"doc-{i}.md",
                "retrievalScore": float(i),
                "position": i,
                "metadata": {"documentId": f"doc-{i}", "name": f"doc-{i}.md", "chunkId": f"d{i}", "chunkIndex": i},
            }
            for i in range(60)
        ]
        start = time.perf_counter()
        result = self.selector.select(
            query="How does SQLite indexing affect performance?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        self.assertGreater(result.diagnostics.pool_truncated_count, 0)
        self.assertLessEqual(len(result.all_candidates), self.selector.config.max_pool_candidates)
        self.assertLessEqual(len(result.selected_candidates), self.selector.config.max_selected_documents)
        self.assertLess(elapsed_ms, 200.0)

    # 15. Final context remains within existing ContextManager budget
    def test_15_final_context_stays_within_existing_budget(self) -> None:
        candidates = [
            {
                "id": f"document:big-{i}",
                "sourceType": "document_rag",
                "content": f"Relevant architecture note {i}: " + ("Context allocation preserves reserve tokens. " * 25),
                "sourceId": f"doc-{i}",
                "sourceName": f"spec-{i}.md",
                "retrievalScore": 3.0 - i * 0.1,
                "position": i,
                "metadata": {"documentId": f"doc-{i}", "name": f"spec-{i}.md", "chunkId": f"big-{i}", "chunkIndex": i},
            }
            for i in range(4)
        ]
        result = self.selector.select(
            query="How does context allocation preserve reserve tokens?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        allocation = self.context_manager.allocate(
            result.messages,
            num_ctx=1024,
            response_reserve=256,
            model="qwen3.5:9b",
        )
        self.assertEqual(allocation.safety_margin, CONTEXT_SAFETY_MARGIN)
        self.assertLessEqual(allocation.input_tokens, allocation.available_input_budget)
        self.assertLessEqual(
            allocation.input_tokens + allocation.response_reserve + allocation.safety_margin,
            1024,
        )
        self.assertEqual(allocation.messages[-1]["content"], "How does context allocation preserve reserve tokens?")

    # Active path integration test: TokenEstimator.estimate is only called on selected context
    def test_integration_active_chat_path_and_privacy_safe_diagnostics(self) -> None:
        secret_text = "CONFIDENTIAL_PROJECT_OMEGA_TOKEN_99123"
        request = main.ChatRequest(
            conversationId="smart-ctx-int",
            message="What is the timeout setting?",
            candidates=[
                {
                    "id": "document:hit",
                    "sourceType": "document_rag",
                    "content": "The Ollama timeout setting is 120 seconds.",
                    "sourceId": "doc-hit",
                    "sourceName": "settings.md",
                    "retrievalScore": 3.0,
                    "position": 0,
                    "metadata": {"documentId": "doc-hit", "name": "settings.md", "chunkId": "hit", "chunkIndex": 0},
                },
                {
                    "id": "document:secret-noise",
                    "sourceType": "document_rag",
                    "content": f"Unrelated botany entry mentioning {secret_text}.",
                    "sourceId": "doc-noise",
                    "sourceName": "noise.txt",
                    "retrievalScore": 0.1,
                    "position": 0,
                    "metadata": {"documentId": "doc-noise", "name": "noise.txt", "chunkId": "secret-noise", "chunkIndex": 0},
                },
            ],
        )
        seen_estimated_payloads: list[list[dict]] = []
        real_estimate = main.token_estimator.estimate

        def spy_estimate(messages: list[dict], **kwargs: object) -> int:
            seen_estimated_payloads.append(messages)
            return real_estimate(messages, **kwargs)  # type: ignore[arg-type]

        with (
            patch.object(ollama_client, "count_prompt_tokens", side_effect=AssertionError("preflight forbidden")),
            patch.object(main.token_estimator, "estimate", side_effect=spy_estimate),
            patch.object(
                main,
                "chat_ollama",
                return_value={"content": "120 seconds.", "metrics": {"prompt_tokens": 50}},
            ) as chat_mock,
            self.assertLogs("personaai.api", level="INFO") as logs,
        ):
            response = main.chat(request)

        self.assertEqual(response.response, "120 seconds.")
        # TokenEstimator.estimate() never saw the rejected irrelevant candidate!
        self.assertGreaterEqual(len(seen_estimated_payloads), 1)
        for payload in seen_estimated_payloads:
            serialized = json.dumps(payload)
            self.assertNotIn(secret_text, serialized)
        # Logs never leak private document text!
        joined_logs = "\n".join(logs.output)
        self.assertNotIn(secret_text, joined_logs)
        self.assertIn("selector_rejected_irrelevant=1", joined_logs)
        # Final prompt sent to Ollama stays compact and grounded
        sent = json.dumps(chat_mock.call_args.args[0])
        self.assertIn("120 seconds", sent)
        self.assertNotIn(secret_text, sent)

    def test_integration_fallback_toggle_disables_filtering(self) -> None:
        request = main.ChatRequest(
            conversationId="smart-ctx-off",
            message="What is the timeout setting?",
            useSmartContext=False,
            candidates=[
                {
                    "id": "document:hit",
                    "sourceType": "document_rag",
                    "content": "The Ollama timeout setting is 120 seconds.",
                    "sourceId": "doc-hit",
                    "sourceName": "settings.md",
                    "retrievalScore": 3.0,
                    "position": 0,
                    "metadata": {"documentId": "doc-hit", "name": "settings.md", "chunkId": "hit", "chunkIndex": 0},
                },
                {
                    "id": "document:noise",
                    "sourceType": "document_rag",
                    "content": "Unrelated alpine flower paragraph.",
                    "sourceId": "doc-noise",
                    "sourceName": "noise.txt",
                    "retrievalScore": 0.1,
                    "position": 0,
                    "metadata": {"documentId": "doc-noise", "name": "noise.txt", "chunkId": "noise", "chunkIndex": 0},
                },
            ],
        )
        with patch.object(
            main,
            "chat_ollama",
            return_value={"content": "ok", "metrics": {}},
        ) as chat_mock:
            main.chat(request)

        sent = json.dumps(chat_mock.call_args.args[0])
        self.assertIn("alpine flower", sent)
        self.assertIn("120 seconds", sent)

    def test_16_trimming_preserves_adjacent_qualification_contrast_sentence(self) -> None:
        filler = " ".join(
            f"Routine scheduling note {i} covers desk bookings and lunch rotations."
            for i in range(18)
        )
        starters = [
            "However, local mode skips cloud telemetry entirely.",
            "  \"although cached reads bypass locking during snapshots.\"",
            "(unless recovery replays uncheckpointed journal entries.)",
            "- except when manual vacuum compacts the database file.",
            "OTHERWISE stale index pointers remain visible to readers.",
        ]
        for follow_up in starters:
            with self.subTest(follow_up=follow_up):
                # Make the claim sentence strongly match the query and give the
                # following sentence zero query-term overlap so retention proves
                # the adjacent qualification/contrast rule kept it.
                claim = "SQLite checkpointing flushes pages reliably after commits."
                doc_text = f"{filler} {claim} {follow_up} {filler}"
                result = self.selector.select(
                    query="How does SQLite checkpointing flush pages after commits?",
                    system_prompt=SYSTEM_PROMPT,
                    raw_candidates=[
                        {
                            "id": "document:qual",
                            "sourceType": "document_rag",
                            "content": doc_text,
                            "sourceId": "doc-qual",
                            "sourceName": "storage.md",
                            "retrievalScore": 3.0,
                            "position": 0,
                            "metadata": {"documentId": "doc-qual", "name": "storage.md", "chunkId": "qual", "chunkIndex": 0},
                        }
                    ],
                    token_estimator=self.estimator,
                )
                selected = result.selected_candidates[0]
                self.assertTrue(selected.was_trimmed)
                effective = selected.effective_content()
                self.assertIn(claim, effective)
                self.assertIn(follow_up.strip(), effective)

    def test_17_partial_archive_history_range_overlap_suppressed_same_conv_only(self) -> None:
        # Retained history holds positions 10 and 11 in conv-1.
        # Archive range 8-10 partially overlaps conv-1 (only position 10 is retained).
        # Archive range 8-10 in conv-2 must NOT be treated as overlapping conv-1.
        candidates = [
            {
                "id": "h10",
                "sourceType": "conversation_history",
                "role": "user",
                "content": "Let us review the SQLite backup schedule.",
                "sourceId": "conv-1",
                "position": 10,
            },
            {
                "id": "h11",
                "sourceType": "conversation_history",
                "role": "assistant",
                "content": "Backups run locally whenever the user triggers export.",
                "sourceId": "conv-1",
                "position": 11,
            },
            {
                "id": "archive:partial-same-conv",
                "sourceType": "conversation_archive",
                "content": "- Topic: SQLite backup schedule\n  Status: current\n  Discussed local SQLite backup schedule and export triggers.\n  Provenance: conversation conv-1, messages 8-10",
                "sourceId": "conv-1",
                "sourceName": "SQLite backup schedule",
                "retrievalScore": 2.5,
                "position": 8,
                "metadata": {"provenance": {"conversationId": "conv-1", "sourceStartIndex": 8, "sourceEndIndex": 10}},
            },
            {
                "id": "archive:other-conv-same-indices",
                "sourceType": "conversation_archive",
                "content": "- Topic: Encryption key rotation\n  Status: current\n  Archive rotation notes cover offline export key verification.\n  Provenance: conversation conv-2, messages 8-10",
                "sourceId": "conv-2",
                "sourceName": "Encryption key rotation",
                "retrievalScore": 2.2,
                "position": 8,
                "metadata": {"provenance": {"conversationId": "conv-2", "sourceStartIndex": 8, "sourceEndIndex": 10}},
            },
        ]
        result = self.selector.select(
            query="How do SQLite backup schedule and encryption key rotation work?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        selected_ids = {c.candidate_id for c in result.selected_candidates}
        self.assertNotIn("archive:partial-same-conv", selected_ids)
        self.assertIn("archive:other-conv-same-indices", selected_ids)
        self.assertEqual(result.diagnostics.overlap_with_history_removed_count, 1)

    def test_18_older_decision_turn_remains_grouped_when_selected(self) -> None:
        candidates = [
            {
                "id": "d-user",
                "sourceType": "conversation_history",
                "role": "user",
                "content": "We decided to keep telemetry disabled for the offline desktop release.",
                "sourceId": "conv-decision",
                "position": 0,
            },
            {
                "id": "d-asst",
                "sourceType": "conversation_history",
                "role": "assistant",
                "content": "Understood — no outbound metrics will be sent in that build.",
                "sourceId": "conv-decision",
                "position": 1,
            },
        ]
        unrelated = [
            ("What color should the sidebar divider be?", "A soft neutral gray keeps it subtle."),
            ("Should we rename the menu label?", "Short labels like Notes stay readable."),
            ("How many icons fit in the toolbar?", "Five icons fit cleanly on narrow widths."),
            ("Is the font size adjustable?", "Yes, standard zoom shortcuts work."),
            ("Where are sample themes stored?", "In the local assets directory."),
            ("Any updates on the welcome banner?", "The copy has already been approved."),
        ]
        for idx, (u_text, a_text) in enumerate(unrelated, start=1):
            candidates.append({
                "id": f"u-{idx}",
                "sourceType": "conversation_history",
                "role": "user",
                "content": u_text,
                "sourceId": "conv-decision",
                "position": idx * 2,
            })
            candidates.append({
                "id": f"a-{idx}",
                "sourceType": "conversation_history",
                "role": "assistant",
                "content": a_text,
                "sourceId": "conv-decision",
                "position": idx * 2 + 1,
            })

        result = self.selector.select(
            query="For the offline desktop release, what telemetry decision did we make?",
            system_prompt=SYSTEM_PROMPT,
            raw_candidates=candidates,
            token_estimator=self.estimator,
        )
        history_selected = [c for c in result.selected_candidates if c.source_type == "conversation_history"]
        positions = [c.position for c in history_selected]
        self.assertEqual(positions, sorted(positions))
        ids = [c.candidate_id for c in history_selected]
        self.assertIn("d-user", ids)
        self.assertIn("d-asst", ids)
        user_idx = ids.index("d-user")
        self.assertEqual(ids[user_idx + 1], "d-asst")
        self.assertEqual(history_selected[user_idx].role, "user")
        self.assertEqual(history_selected[user_idx + 1].role, "assistant")


if __name__ == "__main__":
    unittest.main()
