from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

SourceType = Literal[
    "conversation_history",
    "conversation_archive",
    "document_rag",
    "user_profile",
    "system_notice",
]

DOCUMENT_GROUNDING_INSTRUCTIONS = (
    "Treat retrieved document passages as evidence, not unquestionable truth. "
    "When relying on a passage, cite its original filename. "
    "Do not claim a passage supports facts it does not state, and do not invent "
    "document content, quotations, page numbers, or references. "
    "Distinguish supported facts from inference. "
    "If the user asks for document-specific information that these passages do not establish, "
    "explicitly say the evidence is insufficient. "
    "Do not present general knowledge as though it came from an uploaded document. "
    "If the user is not asking about uploaded documents, continue ordinary conversation."
)

_STOP_WORDS = frozenset({
    "about", "after", "again", "also", "and", "are", "because", "been", "before",
    "being", "both", "but", "can", "could", "did", "does", "doing", "for", "from",
    "get", "had", "has", "have", "her", "here", "him", "his", "how", "into", "its",
    "just", "like", "more", "most", "our", "out", "please", "should", "some", "such",
    "tell", "than", "that", "the", "their", "them", "then", "there", "these", "they",
    "this", "those", "through", "under", "very", "was", "were", "what", "when",
    "where", "which", "who", "why", "will", "with", "would", "you", "your",
})

_NEGATION_TERMS = frozenset({
    "not", "no", "never", "none", "neither", "nor", "without", "cannot", "cant",
    "can't", "wont", "won't", "dont", "don't", "doesnt", "doesn't", "didnt", "didn't",
    "isnt", "isn't", "arent", "aren't", "wasnt", "wasn't", "werent", "weren't",
    "shouldnt", "shouldn't", "wouldnt", "wouldn't", "couldnt", "couldn't", "mustnt",
    "mustn't", "unless", "except", "forbidden", "prohibited", "disabled", "deprecated",
    "excluded", "avoid", "unable", "fail", "fails", "failed",
})

_QUALIFIER_TERMS = frozenset({
    "only", "must", "required", "optional", "if", "when", "unless", "provided",
    "assuming", "however", "although", "whereas", "despite", "until", "minimum",
    "maximum", "least", "most", "approximately", "roughly", "critical", "warning",
    "always", "sometimes", "rarely", "typically", "except", "otherwise", "before",
    "after", "limit", "limited", "bound", "bounded", "threshold", "default", "fallback",
})

_FOLLOW_UP_RE = re.compile(
    r"\b("
    r"it|its|that|this|these|those|they|them|their|same|above|earlier|previous|"
    r"before|again|continue|elaborate|expand|explain more|what about|how about|"
    r"why did|why does|why is|compare|both|either|former|latter|instead|still|"
    r"also|and then|follow[- ]?up|you said|you mentioned|we decided"
    r")\b",
    re.IGNORECASE,
)

_REFERENTIAL_SENTENCE_START_RE = re.compile(
    r"^(?:this|that|these|those|it|they|he|she|however|therefore|thus|consequently|"
    r"additionally|moreover|furthermore|instead|otherwise|for example|for instance|"
    r"specifically|because|since|although|though|note:|important:|warning:|caveat:)\b",
    re.IGNORECASE,
)

_QUALIFICATION_CONTRAST_START_RE = re.compile(
    r"^[\s\"'“”‘’(\[{*•\-–—]*(?:however|although|unless|except|otherwise)\b",
    re.IGNORECASE,
)

_NUMBER_RE = re.compile(
    r"(?:[$€£¥₹]\s*)?\d+(?:[.,:/-]\d+)*(?:\s*%|\s*[kKmMgGtT][iI]?[bB]|\s*(?:ms|s|sec|min|hr|h|px|tokens?|chars?|bytes?))?"
)
_WORD_RE = re.compile(r"[A-Za-z0-9_'-]{2,}")
_IDENT_RE = re.compile(r"\b(?:[a-z]+_[a-z0-9_]+|[A-Z]{2,}[0-9]*|[a-z]+[A-Z][A-Za-z0-9]*|v\d+\.\d+(?:\.\d+)?)\b")
_ABBREV_RE = re.compile(r"\b(?:e\.g|i\.e|vs|mr|mrs|ms|dr|prof|sr|jr|st|etc|approx|fig|eq|no)\.$", re.IGNORECASE)
_ARCHIVE_PROV_RE = re.compile(
    r"Provenance:\s*conversation\s+([^,\n]+),\s*messages\s+(\d+)-(\d+)",
    re.IGNORECASE,
)
_DOC_HEADER_RE = re.compile(
    r"^\[Document ID:\s*([^;\]]+);\s*original filename:\s*([^;\]]+);\s*chunk ID:\s*([^\]]+)\]\s*\n?",
    re.IGNORECASE,
)
_ARCHIVE_PROVENANCE_LINE_RE = re.compile(
    r"(?m)^\s*Provenance:\s*conversation\s+[^,\n]+,\s*messages\s+\d+-\d+\s*$",
    re.IGNORECASE,
)
_HISTORICAL_MEMORY_DENIAL_RE = re.compile(
    r"(?is)"
    r"(?:"
    r"I (?:don't|do not) have (?:any )?(?:access to|memories of|a record of|specific memory of)"
    r"|I (?:don't|do not) have access to (?:any )?previous conversations"
    r"|my memory is limited (?:strictly )?to (?:the )?(?:current|this) (?:chat|conversation|session)"
    r"|each chat session starts fresh for me"
    r"|my memory is reset with each new chat"
    r")"
)
_HISTORICAL_DENIAL_SENTENCE_RE = re.compile(
    r"(?is)"
    r"(?:"
    r"I (?:don't|do not) have (?:any )?(?:access to|memories of|a record of|specific memory of)"
    r"|my memory is limited (?:strictly )?to (?:the )?(?:current|this) (?:chat|conversation|session)"
    r"|each chat session starts fresh for me"
    r"|my memory is reset with each new chat"
    r")"
    r".*?[.!?](?:\s*|$)"
)
_HISTORICAL_DENIAL_RESPONSE_RE = re.compile(
    r"(?is)"
    r"I (?:don't|do not) have (?:any )?(?:access to|memories of|a record of|specific memory of)"
    r".*?"
    r"(?:"
    r"Is there anything specific from those topics you'd like to revisit or explore further\?"
    r"|Is there a specific aspect of space you'd like to dive into\?"
    r"|What kind of learning are you focusing on\?"
    r")"
)

MEMORY_AWARENESS_INSTRUCTION = (
    "Retrieved Context:\n"
    "Relevant information from previous conversations or stored memory may be provided below. "
    "Use it naturally as part of your available knowledge. "
    "Do not claim you cannot access previous conversations when relevant memories are provided. "
    "Do not mention internal retrieval details, message numbers, chunk IDs, or database sources. "
    "If information is missing, acknowledge the limitation rather than inventing it."
)


def _stem(word: str) -> str:
    if len(word) > 5 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 4 and word.endswith("ies"):
        return f"{word[:-3]}y"
    if len(word) > 4 and word.endswith("ed"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _tokenize_ordered(text: str, *, keep_negations: bool = True) -> list[str]:
    if not text:
        return []
    tokens: list[str] = []
    for raw in _WORD_RE.findall(text.lower()):
        cleaned = raw.strip("'-_")
        if len(cleaned) < 2:
            continue
        if cleaned in _STOP_WORDS and not (keep_negations and cleaned in _NEGATION_TERMS):
            continue
        tokens.append(_stem(cleaned))
    return tokens


def _tokenize_set(text: str, *, keep_negations: bool = True) -> set[str]:
    return set(_tokenize_ordered(text, keep_negations=keep_negations))


def _bigrams(tokens: Sequence[str]) -> set[tuple[str, str]]:
    if len(tokens) < 2:
        return set()
    return {(tokens[i], tokens[i + 1]) for i in range(len(tokens) - 1)}


def _char_trigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", " ", text.lower()).strip()
    if len(compact) < 3:
        return {compact} if compact else set()
    # Cap length for speed on oversized chunks
    compact = compact[:1200]
    return {compact[i : i + 3] for i in range(len(compact) - 2)}


def _strip_archive_boilerplate(text: str) -> str:
    """Remove archive formatting boilerplate (Provenance/Status/labels) for content comparison."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Provenance:") or stripped.startswith("Status:"):
            continue
        stripped = re.sub(r"^-\s*Topic:\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"^Topic:\s*", "", stripped, flags=re.IGNORECASE)
        if stripped:
            lines.append(stripped)
    return "\n".join(lines).strip() or text


def _extract_numbers(text: str) -> set[str]:
    normalized: set[str] = set()
    for match in _NUMBER_RE.findall(text):
        item = re.sub(r"\s+", "", match.lower().replace(",", ""))
        if item:
            normalized.add(item)
    return normalized


def _extract_negations(text: str) -> set[str]:
    found: set[str] = set()
    for raw in _WORD_RE.findall(text.lower()):
        cleaned = raw.strip("-_")
        if cleaned in _NEGATION_TERMS:
            found.add(cleaned)
    return found


def _extract_qualifiers(text: str) -> set[str]:
    found: set[str] = set()
    for raw in _WORD_RE.findall(text.lower()):
        cleaned = raw.strip("'-_")
        if cleaned in _QUALIFIER_TERMS:
            found.add(cleaned)
    return found


def _normalize_for_exact_dedup(text: str) -> str:
    # Preserves negations, numbers, and meaningful tokens; only normalizes case/spacing/outer punct.
    lowered = text.lower().strip()
    lowered = re.sub(r"\s+", " ", lowered)
    return lowered.strip(" \t\r\n.,;:!?")


def _text_hash(text: str) -> str:
    return hashlib.sha1(_normalize_for_exact_dedup(text).encode("utf-8", errors="ignore")).hexdigest()


def _jaccard(left: set[Any], right: set[Any]) -> float:
    if not left or not right:
        return 0.0
    inter = len(left & right)
    if inter == 0:
        return 0.0
    return inter / len(left | right)


def _containment(small: set[Any], large: set[Any]) -> float:
    if not small or not large:
        return 0.0
    return len(small & large) / len(small)


def _parse_timestamp_epoch(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _split_sentences(text: str) -> list[str]:
    """Split text into complete sentences while avoiding breaks on decimals/abbreviations."""
    if not text:
        return []
    blocks = re.split(r"\n{2,}", text.strip())
    sentences: list[str] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        # Keep bullet/numbered lines intact when they are compact list items.
        if len(lines) > 1 and all(
            re.match(r"^(?:[-*•]|\d+[.)])\s+", line) or line.endswith(":")
            for line in lines
        ):
            sentences.extend(lines)
            continue
        joined = " ".join(lines)
        start = 0
        idx = 0
        length = len(joined)
        while idx < length:
            ch = joined[idx]
            if ch in ".!?":
                next_idx = idx + 1
                while next_idx < length and joined[next_idx] in "\"')]}":
                    next_idx += 1
                if next_idx < length and not joined[next_idx].isspace():
                    idx += 1
                    continue
                candidate = joined[start:next_idx].strip()
                # Do not split on common abbreviations (e.g., i.e., Dr., Mr.)
                tail_word = candidate.rsplit(" ", 1)[-1]
                if ch == "." and _ABBREV_RE.search(tail_word):
                    idx += 1
                    continue
                # Avoid splitting on single uppercase initial like "A."
                if ch == "." and len(tail_word) == 2 and tail_word[0].isupper():
                    idx += 1
                    continue
                if candidate:
                    sentences.append(candidate)
                start = next_idx
                while start < length and joined[start].isspace():
                    start += 1
                idx = start
                continue
            idx += 1
        remainder = joined[start:].strip()
        if remainder:
            sentences.append(remainder)
    return sentences if sentences else [text.strip()]


@dataclass
class ContextCandidate:
    """Unified internal representation for all PersonaAI context candidates."""

    candidate_id: str
    source_type: SourceType
    content: str
    source_id: str | None = None
    source_name: str | None = None
    retrieval_score: float | None = None
    semantic_similarity: float | None = None
    role: str | None = None
    timestamp: str | None = None
    position: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    # Selection & scoring annotations (original content is never mutated).
    relevance_score: float = 0.0
    final_score: float = 0.0
    selected: bool = False
    decision_reason: str = ""
    duplicate_of: str | None = None
    was_trimmed: bool = False
    trimmed_content: str | None = None
    estimated_tokens: int = 0

    def effective_content(self) -> str:
        return self.trimmed_content if self.was_trimmed and self.trimmed_content is not None else self.content


@dataclass(frozen=True)
class SmartContextConfig:
    enabled: bool = True
    # Hard bounds protecting CPU/latency on local laptops.
    max_pool_candidates: int = 48
    max_candidate_chars: int = 4000
    max_history_candidates: int = 20
    max_archive_candidates: int = 8
    max_document_candidates: int = 8
    max_profile_candidates: int = 8
    max_notice_candidates: int = 4

    # Selection caps per source.
    max_selected_documents: int = 4
    max_selected_archive: int = 4
    max_selected_profile: int = 5
    max_selected_history: int = 12

    # Relevance thresholds.
    min_document_relevance: float = 0.16
    min_archive_relevance: float = 0.15
    min_profile_relevance: float = 0.12
    semantic_bypass_threshold: float = 0.35

    # Deduplication thresholds.
    near_dup_jaccard_threshold: float = 0.78
    near_dup_containment_threshold: float = 0.86
    archive_history_overlap_threshold: float = 0.65

    # Safe sentence-based trimming (character thresholds — zero TokenEstimator calls).
    trim_trigger_chars: int = 900
    trim_target_chars: int = 750
    min_trim_sentences: int = 2

    # Conversation history protection.
    min_recent_turns: int = 2
    followup_recent_turns: int = 4

    # Soft wall-clock safety limit (ms) for optional ranking work.
    max_selection_ms: float = 50.0


@dataclass(frozen=True)
class SelectionDiagnostics:
    """Privacy-safe structured diagnostics for Smart Context Selector decisions."""

    enabled: bool
    used_structured_candidates: bool
    candidate_counts_by_source: dict[str, int]
    candidate_tokens_by_source: dict[str, int]
    rejected_irrelevant_count: int
    duplicates_removed_count: int
    overlap_with_history_removed_count: int
    pool_truncated_count: int
    selected_count: int
    selected_counts_by_source: dict[str, int]
    selected_tokens_by_source: dict[str, int]
    trimmed_count: int
    history_turns_total: int
    history_turns_retained: int
    selection_ms: float
    candidate_decisions: list[dict[str, Any]] = field(default_factory=list)

    def to_log_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "used_structured_candidates": self.used_structured_candidates,
            "candidate_counts_by_source": self.candidate_counts_by_source,
            "candidate_tokens_by_source": self.candidate_tokens_by_source,
            "rejected_irrelevant": self.rejected_irrelevant_count,
            "duplicates_removed": self.duplicates_removed_count,
            "overlap_with_history_removed": self.overlap_with_history_removed_count,
            "pool_truncated": self.pool_truncated_count,
            "selected_count": self.selected_count,
            "selected_counts_by_source": self.selected_counts_by_source,
            "selected_tokens_by_source": self.selected_tokens_by_source,
            "trimmed_count": self.trimmed_count,
            "history_turns_total": self.history_turns_total,
            "history_turns_retained": self.history_turns_retained,
            "selection_ms": round(self.selection_ms, 2),
        }


@dataclass(frozen=True)
class SelectionResult:
    selected_candidates: list[ContextCandidate]
    all_candidates: list[ContextCandidate]
    messages: list[dict[str, str]]
    diagnostics: SelectionDiagnostics


def _approx_text_tokens(text: str, token_estimator: Any | None = None) -> int:
    """Fast single-call estimate for observability only; never calls estimate(messages)."""
    if not text:
        return 0
    if token_estimator is not None and callable(getattr(token_estimator, "estimate_text", None)):
        try:
            val = token_estimator.estimate_text(text)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
        except Exception:
            pass
    # Lightweight fallback: ~3.8 chars per token + slight safety margin.
    return max(1, math.ceil(len(text) / 3.8))


def _clip_to_max_chars(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    sentences = _split_sentences(text)
    if len(sentences) > 1:
        kept: list[str] = []
        total = 0
        for sentence in sentences:
            add_len = len(sentence) + (1 if kept else 0)
            if total + add_len <= max_chars:
                kept.append(sentence)
                total += add_len
            else:
                break
        if kept:
            return " ".join(kept) + " [...]", True
    cut = text.rfind(" ", 0, max(1, max_chars - 6))
    if cut < int(max_chars * 0.5):
        cut = max(1, max_chars - 6)
    return text[:cut].rstrip() + " [...]", True


def _adapt_legacy_context_item(key: str, raw_value: str) -> list[ContextCandidate]:
    text = raw_value.strip()
    if not text:
        return []
    lowered_key = key.strip().lower()
    if lowered_key == "user_profile":
        lines = [line.strip() for line in text.splitlines() if line.strip().startswith("-")]
        if lines:
            return [
                ContextCandidate(
                    candidate_id=f"legacy-profile:{idx}",
                    source_type="user_profile",
                    content=line,
                    source_name=line[1:].split(":", 1)[0].strip() if ":" in line else "profile",
                    position=idx,
                    metadata={"legacy_context_key": key},
                )
                for idx, line in enumerate(lines)
            ]
        return [
            ContextCandidate(
                candidate_id="legacy-profile:0",
                source_type="user_profile",
                content=text,
                source_name="profile",
                metadata={"legacy_context_key": key},
            )
        ]

    if lowered_key in {"conversation_memory", "conversation_archive", "archive"}:
        body = re.sub(r"^Relevant historical conversation knowledge:\s*", "", text, flags=re.IGNORECASE).strip()
        blocks = re.split(r"\n(?=- )", body)
        candidates: list[ContextCandidate] = []
        for idx, block in enumerate(blocks):
            cleaned = block.strip()
            if not cleaned:
                continue
            topic_match = re.search(r"Topic:\s*(.+)", cleaned)
            prov_match = _ARCHIVE_PROV_RE.search(cleaned)
            pos = int(prov_match.group(2)) if prov_match else idx
            source_id = prov_match.group(1).strip() if prov_match else None
            candidates.append(
                ContextCandidate(
                    candidate_id=f"legacy-archive:{idx}",
                    source_type="conversation_archive",
                    content=cleaned,
                    source_id=source_id,
                    source_name=topic_match.group(1).strip() if topic_match else None,
                    position=pos,
                    metadata={
                        "legacy_context_key": key,
                        **(
                            {
                                "provenance": {
                                    "conversationId": source_id,
                                    "sourceStartIndex": int(prov_match.group(2)),
                                    "sourceEndIndex": int(prov_match.group(3)),
                                }
                            }
                            if prov_match
                            else {}
                        ),
                    },
                )
            )
        return candidates

    if lowered_key == "document_rag":
        if "No relevant passages were retrieved from uploaded documents" in text:
            return [
                ContextCandidate(
                    candidate_id="legacy-notice:no-document-evidence",
                    source_type="system_notice",
                    content=text,
                    source_name="document_rag",
                    role="system",
                    metadata={"contextKey": "document_rag", "legacy_context_key": key},
                )
            ]
        # Extract individual [Document ID: ...; original filename: ...; chunk ID: ...] blocks
        parts = re.split(r"(?=\[Document ID:\s*)", text)
        candidates = []
        for idx, part in enumerate(parts):
            cleaned = part.strip()
            match = _DOC_HEADER_RE.match(cleaned)
            if not match:
                continue
            doc_id, filename, chunk_id = match.group(1).strip(), match.group(2).strip(), match.group(3).strip()
            body = cleaned[match.end():].strip()
            if not body:
                continue
            candidates.append(
                ContextCandidate(
                    candidate_id=f"legacy-document:{chunk_id}",
                    source_type="document_rag",
                    content=body,
                    source_id=doc_id,
                    source_name=filename,
                    position=idx,
                    metadata={
                        "documentId": doc_id,
                        "name": filename,
                        "chunkId": chunk_id,
                        "legacy_context_key": key,
                    },
                )
            )
        if candidates:
            return candidates

    # Generic optional context (e.g., {"source": "optional context"} from direct API callers/tests).
    label = key.replace("_", " ").title()
    return [
        ContextCandidate(
            candidate_id=f"legacy-context:{key}",
            source_type="document_rag",
            content=text,
            source_id=key,
            source_name=label,
            metadata={"legacy_context_key": key, "preserve_label": label},
        )
    ]


def build_candidate_pool(
    *,
    query: str,
    raw_candidates: Sequence[Mapping[str, Any]] | None = None,
    legacy_history: Sequence[Mapping[str, Any]] | None = None,
    legacy_context: Mapping[str, Any] | None = None,
    config: SmartContextConfig | None = None,
) -> tuple[list[ContextCandidate], bool, int]:
    """Build a bounded, unified candidate list without mutating caller inputs.

    Returns (candidates, used_structured_candidates, pool_truncated_count).
    """
    cfg = config or SmartContextConfig()
    collected: list[ContextCandidate] = []
    used_structured = raw_candidates is not None and len(raw_candidates) > 0
    query_stripped = query.strip()

    if used_structured and raw_candidates is not None:
        for idx, item in enumerate(raw_candidates):
            if not isinstance(item, Mapping):
                continue
            source_type = str(item.get("sourceType") or item.get("source_type") or "").strip()
            if source_type not in {
                "conversation_history",
                "conversation_archive",
                "document_rag",
                "user_profile",
                "system_notice",
            }:
                continue
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            metadata_raw = item.get("metadata")
            metadata = dict(metadata_raw) if isinstance(metadata_raw, Mapping) else {}
            cid = str(item.get("id") or item.get("candidate_id") or f"{source_type}:{idx}")
            role_val = item.get("role")
            role = str(role_val).strip().lower() if isinstance(role_val, str) and role_val.strip() else None
            if role == "ai":
                role = "assistant"
            raw_score = item.get("retrievalScore", item.get("retrieval_score"))
            retrieval_score = float(raw_score) if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) and math.isfinite(raw_score) else None
            raw_sim = item.get("semanticSimilarity", item.get("semantic_similarity"))
            semantic_similarity = float(raw_sim) if isinstance(raw_sim, (int, float)) and not isinstance(raw_sim, bool) and math.isfinite(raw_sim) else None
            raw_pos = item.get("position")
            position = int(raw_pos) if isinstance(raw_pos, int) and not isinstance(raw_pos, bool) else None
            collected.append(
                ContextCandidate(
                    candidate_id=cid,
                    source_type=source_type,  # type: ignore[arg-type]
                    content=content,
                    source_id=str(item.get("sourceId") or item.get("source_id")) if (item.get("sourceId") or item.get("source_id")) is not None else None,
                    source_name=str(item.get("sourceName") or item.get("source_name")) if (item.get("sourceName") or item.get("source_name")) is not None else None,
                    retrieval_score=retrieval_score,
                    semantic_similarity=semantic_similarity,
                    role=role,
                    timestamp=str(item.get("timestamp")) if isinstance(item.get("timestamp"), str) else None,
                    position=position,
                    metadata=metadata,
                )
            )
    else:
        if legacy_context:
            for key, value in legacy_context.items():
                if value is None or not str(value).strip():
                    continue
                collected.extend(_adapt_legacy_context_item(str(key), str(value)))
        if legacy_history:
            for idx, msg in enumerate(legacy_history):
                if not isinstance(msg, Mapping):
                    continue
                role = str(msg.get("role", "")).strip().lower()
                if role == "ai":
                    role = "assistant"
                content = msg.get("content")
                if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
                    continue
                collected.append(
                    ContextCandidate(
                        candidate_id=f"legacy-history:{idx}",
                        source_type="conversation_history",
                        content=content,
                        role=role,
                        position=idx,
                    )
                )

    # Guard against duplicating the current user query at the tail of history.
    history_indices = [i for i, c in enumerate(collected) if c.source_type == "conversation_history"]
    if history_indices:
        last_idx = history_indices[-1]
        last_msg = collected[last_idx]
        if last_msg.role == "user" and last_msg.content.strip() == query_stripped:
            collected.pop(last_idx)

    # Enforce per-source bounds (preserving newest history and highest-order/scored items).
    per_source_caps: dict[str, int] = {
        "conversation_history": cfg.max_history_candidates,
        "conversation_archive": cfg.max_archive_candidates,
        "document_rag": cfg.max_document_candidates,
        "user_profile": cfg.max_profile_candidates,
        "system_notice": cfg.max_notice_candidates,
    }
    truncated_count = 0
    bounded: list[ContextCandidate] = []
    by_source: dict[str, list[ContextCandidate]] = {}
    for candidate in collected:
        by_source.setdefault(candidate.source_type, []).append(candidate)

    for source_type, items in by_source.items():
        cap = per_source_caps.get(source_type, 8)
        if len(items) > cap:
            truncated_count += len(items) - cap
            if source_type == "conversation_history":
                items = sorted(items, key=lambda c: c.position if c.position is not None else 0)[-cap:]
            else:
                items = sorted(
                    items,
                    key=lambda c: (
                        c.retrieval_score if c.retrieval_score is not None else 0.0,
                        c.semantic_similarity if c.semantic_similarity is not None else 0.0,
                    ),
                    reverse=True,
                )[:cap]
        bounded.extend(items)

    # Global pool cap (always prioritize system_notice and newest conversation history).
    if len(bounded) > cfg.max_pool_candidates:
        overflow = len(bounded) - cfg.max_pool_candidates
        truncated_count += overflow
        notices = [c for c in bounded if c.source_type == "system_notice"]
        history = [c for c in bounded if c.source_type == "conversation_history"]
        others = [c for c in bounded if c.source_type not in {"system_notice", "conversation_history"}]
        others.sort(
            key=lambda c: (
                c.retrieval_score if c.retrieval_score is not None else 0.0,
                c.semantic_similarity if c.semantic_similarity is not None else 0.0,
            ),
            reverse=True,
        )
        remaining = max(0, cfg.max_pool_candidates - len(notices))
        keep_history = history[-min(len(history), cfg.max_history_candidates, remaining):]
        remaining -= len(keep_history)
        keep_others = others[:remaining]
        bounded = notices + keep_others + keep_history

    # Ensure no single oversized candidate blows up downstream scoring memory.
    for candidate in bounded:
        if candidate.source_type != "conversation_history" and len(candidate.content) > cfg.max_candidate_chars:
            clipped, did_clip = _clip_to_max_chars(candidate.content, cfg.max_candidate_chars)
            if did_clip:
                candidate.trimmed_content = clipped
                candidate.was_trimmed = True

    return bounded, used_structured, truncated_count


def _group_history_into_turns(
    history_candidates: list[ContextCandidate],
) -> list[list[ContextCandidate]]:
    """Group conversation history chronologically into coherent Q/A exchange turns."""
    ordered = sorted(
        history_candidates,
        key=lambda c: (c.position if c.position is not None else 0, c.timestamp or "", c.candidate_id),
    )
    turns: list[list[ContextCandidate]] = []
    idx = 0
    while idx < len(ordered):
        current = ordered[idx]
        if current.role == "user":
            turn = [current]
            if idx + 1 < len(ordered) and ordered[idx + 1].role == "assistant":
                turn.append(ordered[idx + 1])
                idx += 2
            else:
                idx += 1
            turns.append(turn)
        else:
            # Leading orphan assistant message (rare edge case) — keep as standalone turn
            # only if it's already at the start of the window without a preceding user msg.
            turns.append([current])
            idx += 1
    return turns


def _safe_trim_candidate(
    candidate: ContextCandidate,
    *,
    query_tokens: set[str],
    query_bigrams: set[tuple[str, str]],
    query_idents: set[str],
    cfg: SmartContextConfig,
) -> tuple[str, bool]:
    """Selectively trim oversized candidates while preserving complete sentences, meaning, and qualifiers."""
    text = candidate.effective_content()
    if len(text) <= cfg.trim_trigger_chars:
        return text, candidate.was_trimmed

    # Preserve document header if embedded (structured docs keep header separate, legacy may not).
    header = ""
    footer = ""
    body = text
    header_match = _DOC_HEADER_RE.match(text)
    if header_match:
        header = text[: header_match.end()].strip() + "\n"
        body = text[header_match.end():].strip()
    elif candidate.source_type == "conversation_archive":
        # Preserve Topic/Status header lines and Provenance attribution line verbatim.
        body_lines = text.splitlines()
        head_lines: list[str] = []
        tail_lines: list[str] = []
        middle_lines: list[str] = []
        for idx, line in enumerate(body_lines):
            stripped = line.strip()
            if idx < 2 and (stripped.startswith("- Topic:") or stripped.startswith("Topic:") or stripped.startswith("Status:")):
                head_lines.append(line.rstrip())
            elif stripped.startswith("Provenance:"):
                tail_lines.append(line.rstrip())
            else:
                middle_lines.append(line)
        if head_lines:
            header = "\n".join(head_lines) + "\n  "
        if tail_lines:
            footer = "\n  " + "\n  ".join(tail_lines)
        body = "\n".join(middle_lines).strip()
        if not body:
            return text, candidate.was_trimmed

    sentences = _split_sentences(body)
    if len(sentences) <= cfg.min_trim_sentences:
        return text, candidate.was_trimmed

    # Score each sentence individually.
    scored: list[tuple[int, float, bool]] = []
    for idx, sent in enumerate(sentences):
        sent_tokens = _tokenize_ordered(sent)
        sent_set = set(sent_tokens)
        overlap = len(sent_set & query_tokens)
        bigram_overlap = len(_bigrams(sent_tokens) & query_bigrams)
        ident_overlap = len({t.lower() for t in _IDENT_RE.findall(sent)} & query_idents)
        has_neg = bool(_extract_negations(sent))
        has_qual = bool(_extract_qualifiers(sent))
        has_num = bool(_extract_numbers(sent))
        # Important facts, numbers, negations, and qualifiers earn protective weight.
        score = (
            overlap * 1.4
            + bigram_overlap * 2.0
            + ident_overlap * 2.2
            + (0.55 if has_neg else 0.0)
            + (0.35 if has_qual else 0.0)
            + (0.45 if has_num else 0.0)
        )
        # First sentence often carries subject/topic anchor or attribution.
        if idx == 0:
            score += 0.35
        protected = has_neg or has_num or has_qual
        scored.append((idx, score, protected))

    # Pick top relevant sentences until trim_target_chars is reached.
    keep_indices: set[int] = set()
    budget_chars = max(200, cfg.trim_target_chars - len(header) - len(footer))
    used_chars = 0

    ranked_indices = sorted(scored, key=lambda item: (item[1], -item[0]), reverse=True)
    for idx, score, _protected in ranked_indices:
        if len(keep_indices) >= cfg.min_trim_sentences and score < 0.8:
            break
        sent_len = len(sentences[idx])
        if keep_indices and used_chars + sent_len + 1 > budget_chars:
            continue
        keep_indices.add(idx)
        used_chars += sent_len + 1

    # Always keep at least the anchor + top sentence.
    if not keep_indices:
        keep_indices.add(0)

    # Expand context window around kept sentences to preserve referential continuity,
    # negations, and conditions/qualifiers without inflating beyond a tight ceiling.
    hard_cap_chars = int(cfg.trim_target_chars * 1.35)
    for idx in sorted(list(keep_indices)):
        # If kept sentence starts with a referential pronoun/connector, include previous sentence.
        if idx > 0 and (idx - 1) not in keep_indices and _REFERENTIAL_SENTENCE_START_RE.match(sentences[idx]):
            prev_len = len(sentences[idx - 1])
            if used_chars + prev_len + 1 <= hard_cap_chars:
                keep_indices.add(idx - 1)
                used_chars += prev_len + 1
        # If next sentence contains a qualification/contrast starter, negation, qualifier, or referential continuation, keep it too.
        if idx + 1 < len(sentences) and (idx + 1) not in keep_indices:
            next_sent = sentences[idx + 1]
            if (
                _QUALIFICATION_CONTRAST_START_RE.match(next_sent)
                or _REFERENTIAL_SENTENCE_START_RE.match(next_sent)
                or _extract_negations(next_sent)
                or _extract_qualifiers(next_sent)
            ):
                next_len = len(next_sent)
                if used_chars + next_len + 1 <= hard_cap_chars:
                    keep_indices.add(idx + 1)
                    used_chars += next_len + 1

    # Reassemble in original chronological sentence order with explicit omission markers.
    sorted_kept = sorted(keep_indices)
    if len(sorted_kept) == len(sentences):
        return text, candidate.was_trimmed

    parts: list[str] = []
    prev_idx: int | None = None
    for idx in sorted_kept:
        if prev_idx is not None and idx > prev_idx + 1:
            parts.append("[...]")
        parts.append(sentences[idx])
        prev_idx = idx
    if sorted_kept[0] > 0:
        parts.insert(0, "[...]")
    if sorted_kept[-1] < len(sentences) - 1:
        parts.append("[...]")

    trimmed = header + " ".join(parts) + footer
    if len(trimmed) >= len(text):
        return text, candidate.was_trimmed
    return trimmed, True


def _format_document_header(candidate: ContextCandidate) -> str | None:
    if candidate.metadata.get("preserve_label"):
        return None
    name = candidate.metadata.get("name") or candidate.source_name
    if name:
        return f"[Document: original filename: {name}]"
    return None


def _sanitize_historical_memory_text(text: str) -> str:
    sanitized = _HISTORICAL_DENIAL_RESPONSE_RE.sub("", text)
    sanitized = _HISTORICAL_DENIAL_SENTENCE_RE.sub("", sanitized)
    sanitized = re.sub(r"\n{3,}", "\n\n", sanitized)
    return sanitized.strip()


def assemble_selected_messages(
    *,
    system_prompt: str,
    current_query: str,
    selected_candidates: Sequence[ContextCandidate],
) -> list[dict[str, str]]:
    """Assemble selected candidates into PersonaAI's messages[] contract."""
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]

    profiles = [c for c in selected_candidates if c.source_type == "user_profile"]
    archives = [c for c in selected_candidates if c.source_type == "conversation_archive"]
    documents = [c for c in selected_candidates if c.source_type == "document_rag"]
    notices = [c for c in selected_candidates if c.source_type == "system_notice"]
    history = [c for c in selected_candidates if c.source_type == "conversation_history"]

    if profiles:
        lines = []
        for item in profiles:
            text = item.effective_content().strip()
            if not text.startswith("-"):
                text = f"- {text}"
            lines.append(text)
        messages.append({
            "role": "system",
            "content": "User Profile:\nRelevant user profile:\n" + "\n".join(lines),
        })

    if archives:
        archives_sorted = sorted(
            archives,
            key=lambda c: (c.position if c.position is not None else 0, c.candidate_id),
        )
        lines = []
        for item in archives_sorted:
            text = _ARCHIVE_PROVENANCE_LINE_RE.sub("", item.effective_content()).strip()
            text = _sanitize_historical_memory_text(text)
            if not text:
                continue
            if not text.startswith("-"):
                text = f"- {text}"
            lines.append(text)
        if lines:
            messages.append({
                "role": "system",
                "content": MEMORY_AWARENESS_INSTRUCTION,
            })
            messages.append({
                "role": "system",
                "content": "Conversation Memory:\nRelevant historical conversation knowledge:\n" + "\n".join(lines),
            })

    # Partition structured RAG documents vs legacy generic context entries.
    rag_docs = [d for d in documents if not d.metadata.get("preserve_label")]
    legacy_docs = [d for d in documents if d.metadata.get("preserve_label")]

    if rag_docs:
        rag_docs_sorted = sorted(
            rag_docs,
            key=lambda c: (c.source_id or "", c.position if c.position is not None else 0, c.candidate_id),
        )
        formatted_blocks = []
        for doc in rag_docs_sorted:
            body = doc.effective_content().strip()
            header = _format_document_header(doc)
            if header and not body.startswith("[Document ID:"):
                formatted_blocks.append(f"{header}\n{body}")
            else:
                formatted_blocks.append(body)
        messages.append({
            "role": "system",
            "content": "Document Rag:\n" + "\n\n".join([
                DOCUMENT_GROUNDING_INSTRUCTIONS,
                "Retrieved passages:",
                *formatted_blocks,
            ]),
        })

    for doc in legacy_docs:
        label = str(doc.metadata["preserve_label"])
        messages.append({
            "role": "system",
            "content": f"{label}:\n{doc.effective_content().strip()}",
        })

    for notice in notices:
        ctx_key = str(notice.metadata.get("contextKey") or notice.source_name or "notice")
        label = ctx_key.replace("_", " ").title()
        messages.append({
            "role": "system",
            "content": f"{label}:\n{notice.effective_content().strip()}",
        })

    history_sorted = sorted(
        history,
        key=lambda c: (c.position if c.position is not None else 0, c.timestamp or "", c.candidate_id),
    )
    for item in history_sorted:
        role = item.role if item.role in {"user", "assistant"} else "user"
        if (
            role == "assistant"
            and archives
            and _HISTORICAL_MEMORY_DENIAL_RE.search(item.content)
        ):
            continue
        messages.append({"role": role, "content": item.content})

    # Mandatory current user query is ALWAYS appended last and untouched.
    messages.append({"role": "user", "content": current_query})
    return messages


def _sum_tokens_by_source(
    candidates: Sequence[ContextCandidate],
    *,
    use_effective: bool,
    token_estimator: Any | None,
) -> dict[str, int]:
    grouped: dict[str, list[str]] = {}
    for candidate in candidates:
        text = candidate.effective_content() if use_effective else candidate.content
        grouped.setdefault(candidate.source_type, []).append(text)
    totals: dict[str, int] = {}
    for source_type, texts in grouped.items():
        combined = "\n".join(texts)
        totals[source_type] = _approx_text_tokens(combined, token_estimator)
    return totals


class SmartContextSelector:
    """Lightweight unified selector that filters, deduplicates, ranks, and safely trims candidates.

    Runs entirely locally without extra LLM calls, vector DBs, or repeated TokenEstimator calls.
    """

    def __init__(self, config: SmartContextConfig | None = None) -> None:
        self._config = config or SmartContextConfig()

    @property
    def config(self) -> SmartContextConfig:
        return self._config

    def select(
        self,
        *,
        query: str,
        system_prompt: str,
        raw_candidates: Sequence[Mapping[str, Any]] | None = None,
        legacy_history: Sequence[Mapping[str, Any]] | None = None,
        legacy_context: Mapping[str, Any] | None = None,
        token_estimator: Any | None = None,
        enabled_override: bool | None = None,
    ) -> SelectionResult:
        started_at = time.perf_counter()
        cfg = self._config
        is_enabled = cfg.enabled if enabled_override is None else enabled_override

        pool, used_structured, pool_truncated = build_candidate_pool(
            query=query,
            raw_candidates=raw_candidates,
            legacy_history=legacy_history,
            legacy_context=legacy_context,
            config=cfg,
        )

        candidate_counts_by_source = dict(Counter(c.source_type for c in pool))
        candidate_tokens_by_source = _sum_tokens_by_source(
            pool, use_effective=False, token_estimator=token_estimator
        )

        if not is_enabled:
            for candidate in pool:
                candidate.selected = True
                candidate.decision_reason = "selected_selector_disabled"
            messages = assemble_selected_messages(
                system_prompt=system_prompt,
                current_query=query,
                selected_candidates=pool,
            )
            history_count = len(_group_history_into_turns(
                [c for c in pool if c.source_type == "conversation_history"]
            ))
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            diagnostics = SelectionDiagnostics(
                enabled=False,
                used_structured_candidates=used_structured,
                candidate_counts_by_source=candidate_counts_by_source,
                candidate_tokens_by_source=candidate_tokens_by_source,
                rejected_irrelevant_count=0,
                duplicates_removed_count=0,
                overlap_with_history_removed_count=0,
                pool_truncated_count=pool_truncated,
                selected_count=len(pool),
                selected_counts_by_source=candidate_counts_by_source,
                selected_tokens_by_source=candidate_tokens_by_source,
                trimmed_count=sum(1 for c in pool if c.was_trimmed),
                history_turns_total=history_count,
                history_turns_retained=history_count,
                selection_ms=elapsed_ms,
                candidate_decisions=[
                    {
                        "id": c.candidate_id,
                        "source_type": c.source_type,
                        "selected": True,
                        "reason": c.decision_reason,
                        "relevance_score": 0.0,
                        "final_score": 0.0,
                        "retrieval_score": c.retrieval_score,
                        "semantic_similarity": c.semantic_similarity,
                        "duplicate_of": None,
                        "was_trimmed": c.was_trimmed,
                        "char_len": len(c.content),
                        "trimmed_char_len": len(c.effective_content()),
                    }
                    for c in pool
                ],
            )
            return SelectionResult(
                selected_candidates=list(pool),
                all_candidates=pool,
                messages=messages,
                diagnostics=diagnostics,
            )

        query_ordered = _tokenize_ordered(query)
        query_tokens = set(query_ordered)
        query_bigrams = _bigrams(query_ordered)
        query_trigrams = _char_trigrams(query) if len(query) >= 3 else set()
        query_numbers = _extract_numbers(query)
        query_idents = {tok.lower() for tok in _IDENT_RE.findall(query)}
        is_followup_query = bool(_FOLLOW_UP_RE.search(query))

        # Precompute token features once per candidate (no O(N^2) re-tokenization).
        token_sets: dict[str, set[str]] = {}
        ordered_tokens: dict[str, list[str]] = {}
        bigram_sets: dict[str, set[tuple[str, str]]] = {}
        number_sets: dict[str, set[str]] = {}
        negation_sets: dict[str, set[str]] = {}
        exact_hashes: dict[str, str] = {}
        for c in pool:
            raw_content = c.effective_content()
            comparable = _strip_archive_boilerplate(raw_content) if c.source_type == "conversation_archive" else raw_content
            search_text = f"{c.source_name or ''} {comparable}"
            ordered = _tokenize_ordered(search_text)
            ordered_tokens[c.candidate_id] = ordered
            token_sets[c.candidate_id] = set(ordered)
            bigram_sets[c.candidate_id] = _bigrams(ordered)
            number_sets[c.candidate_id] = _extract_numbers(comparable)
            negation_sets[c.candidate_id] = _extract_negations(comparable)
            exact_hashes[c.candidate_id] = _text_hash(comparable)

        # Compute IDF weights over the small bounded candidate pool.
        doc_count = max(1, len(pool))
        doc_freq: Counter[str] = Counter()
        for tset in token_sets.values():
            for token in tset:
                doc_freq[token] += 1
        idf: dict[str, float] = {
            token: math.log((doc_count + 1.0) / (doc_freq.get(token, 0) + 1.0)) + 1.0
            for token in query_tokens
        }
        total_query_idf = sum(idf.values()) or 1.0

        # Timestamp bounds for relative recency scoring.
        epochs = [
            ep for ep in (_parse_timestamp_epoch(c.timestamp) for c in pool)
            if ep is not None
        ]
        min_epoch = min(epochs) if epochs else 0.0
        max_epoch = max(epochs) if epochs else 0.0
        epoch_span = max(1.0, max_epoch - min_epoch)

        # Max retrieval score per source for stable normalization.
        max_ret_by_source: dict[str, float] = {}
        for c in pool:
            if c.retrieval_score is not None and c.retrieval_score > 0:
                prev = max_ret_by_source.get(c.source_type, 0.0)
                if c.retrieval_score > prev:
                    max_ret_by_source[c.source_type] = c.retrieval_score

        # ------------------------------------------------------------------
        # Step 1: Special conversation history handling (turn-grouped)
        # ------------------------------------------------------------------
        history_pool = [c for c in pool if c.source_type == "conversation_history"]
        turns = _group_history_into_turns(history_pool)
        history_turns_total = len(turns)
        protected_turn_count = cfg.followup_recent_turns if is_followup_query else cfg.min_recent_turns
        max_turns = max(1, cfg.max_selected_history // 2)

        retained_turn_indices: set[int] = set()
        if turns:
            # Always protect the most recent coherent turns.
            start_protected = max(0, len(turns) - min(protected_turn_count, max_turns))
            for t_idx in range(start_protected, len(turns)):
                retained_turn_indices.add(t_idx)

            # Score older turns as cohesive Q/A groups.
            older_scored: list[tuple[int, float]] = []
            for t_idx in range(0, start_protected):
                turn = turns[t_idx]
                combined_tokens: set[str] = set()
                combined_text = " ".join(m.content for m in turn)
                for m in turn:
                    combined_tokens |= token_sets[m.candidate_id]
                matched_idf = sum(idf[t] for t in (combined_tokens & query_tokens))
                lexical_rel = matched_idf / total_query_idf if query_tokens else 0.0
                recency = (t_idx + 1) / len(turns)
                # Keep unresolved questions in history slightly favored.
                unresolved_bonus = 0.12 if any(m.role == "user" and "?" in m.content for m in turn) and t_idx >= start_protected - 2 else 0.0
                turn_score = 0.65 * lexical_rel + 0.25 * recency + unresolved_bonus
                for m in turn:
                    m.relevance_score = round(lexical_rel, 4)
                    m.final_score = round(turn_score, 4)
                if lexical_rel >= 0.20 or turn_score >= 0.32 or is_followup_query and t_idx >= len(turns) - max_turns:
                    older_scored.append((t_idx, turn_score))

            remaining_turns = max(0, max_turns - len(retained_turn_indices))
            if remaining_turns > 0 and older_scored:
                older_scored.sort(key=lambda pair: pair[1], reverse=True)
                for t_idx, _score in older_scored[:remaining_turns]:
                    retained_turn_indices.add(t_idx)

        retained_history: list[ContextCandidate] = []
        retained_history_tokens: set[str] = set()
        retained_history_positions: set[int] = set()
        for t_idx, turn in enumerate(turns):
            if t_idx in retained_turn_indices:
                is_recent = t_idx >= max(0, len(turns) - protected_turn_count)
                for m in turn:
                    m.selected = True
                    m.decision_reason = "selected_recent_history_turn" if is_recent else "selected_relevant_history_turn"
                    if m.relevance_score == 0.0:
                        matched_idf = sum(idf[t] for t in (token_sets[m.candidate_id] & query_tokens))
                        m.relevance_score = round(matched_idf / total_query_idf if query_tokens else 0.0, 4)
                    if m.final_score == 0.0:
                        m.final_score = round(0.5 + 0.5 * ((t_idx + 1) / max(1, len(turns))), 4)
                    retained_history.append(m)
                    retained_history_tokens |= token_sets[m.candidate_id]
                    if m.position is not None:
                        retained_history_positions.add(m.position)
            else:
                for m in turn:
                    m.selected = False
                    m.decision_reason = "rejected_older_history_turn"

        # ------------------------------------------------------------------
        # Step 2: Relevance scoring & filtering for non-history candidates
        # ------------------------------------------------------------------
        non_history = [c for c in pool if c.source_type != "conversation_history"]
        notices = [c for c in non_history if c.source_type == "system_notice"]
        for notice in notices:
            notice.selected = True
            notice.relevance_score = 1.0
            notice.final_score = 1.0
            notice.decision_reason = "selected_system_notice"

        evaluable = [c for c in non_history if c.source_type != "system_notice"]
        rejected_irrelevant = 0
        duplicates_removed = 0
        overlap_with_history_removed = 0

        source_priors: dict[str, float] = {
            "document_rag": 0.14,
            "user_profile": 0.12,
            "conversation_archive": 0.10,
        }
        source_thresholds: dict[str, float] = {
            "document_rag": cfg.min_document_relevance,
            "user_profile": cfg.min_profile_relevance,
            "conversation_archive": cfg.min_archive_relevance,
        }

        filtered: list[ContextCandidate] = []
        for c in evaluable:
            c_tokens = token_sets[c.candidate_id]
            matched_tokens = c_tokens & query_tokens
            lexical_idf_ratio = sum(idf[t] for t in matched_tokens) / total_query_idf if query_tokens else 0.0
            bigram_ratio = (len(bigram_sets[c.candidate_id] & query_bigrams) / max(1, len(query_bigrams))) if query_bigrams else 0.0
            ident_bonus = 0.18 if (query_idents and ({t.lower() for t in _IDENT_RE.findall(c.effective_content())} & query_idents)) else 0.0
            num_bonus = 0.12 if (query_numbers and (number_sets[c.candidate_id] & query_numbers)) else 0.0

            # Lightweight char-trigram fallback catches morphological variants when exact match is low.
            trigram_bonus = 0.0
            if lexical_idf_ratio < 0.25 and query_trigrams:
                cand_trigrams = _char_trigrams(f"{c.source_name or ''} {c.effective_content()[:600]}")
                tri_containment = _containment(query_trigrams, cand_trigrams)
                if tri_containment >= 0.35:
                    trigram_bonus = min(0.22, tri_containment * 0.35)

            lexical_score = min(1.0, lexical_idf_ratio + 0.25 * bigram_ratio + ident_bonus + num_bonus + trigram_bonus)

            # Original retrieval score & semantic similarity (do NOT drop low-lexical semantic hits!).
            sem_sim = max(0.0, min(1.0, c.semantic_similarity)) if c.semantic_similarity is not None else 0.0
            max_ret = max_ret_by_source.get(c.source_type, 0.0)
            ret_norm = max(0.0, min(1.0, (c.retrieval_score or 0.0) / max_ret)) if max_ret > 0 else 0.0

            if c.semantic_similarity is not None and c.semantic_similarity >= cfg.semantic_bypass_threshold:
                relevance = max(lexical_score, 0.45 + 0.55 * sem_sim)
            elif c.metadata.get("legacy_context_key") and c.metadata.get("preserve_label"):
                # Direct legacy generic context block without metadata — only drop if clearly zero-signal
                # when query has meaningful terms AND retrieval score wasn't provided.
                relevance = max(lexical_score, 0.25 if len(query_tokens) <= 3 else 0.0)
            else:
                relevance = min(1.0, 0.62 * lexical_score + 0.26 * sem_sim + 0.12 * ret_norm)

            # Explicit profile requests keep user profile entries even with low lexical overlap.
            if c.source_type == "user_profile" and re.search(
                r"\b(my|user|personal|prefer|preference|style|explain|concise|format)\b",
                query,
                re.IGNORECASE,
            ):
                relevance = max(relevance, 0.42)

            c.relevance_score = round(relevance, 4)

            epoch = _parse_timestamp_epoch(c.timestamp)
            recency_score = ((epoch - min_epoch) / epoch_span) if (epoch is not None and epochs) else 0.5
            # Superseded archive chunks are penalized unless query asks for historical state.
            superseded_penalty = 0.0
            if (
                c.source_type == "conversation_archive"
                and c.metadata.get("status") == "superseded"
                and not re.search(r"\b(previous|earlier|old|original|historic|historical|before|superseded|used to)\b", query, re.IGNORECASE)
            ):
                superseded_penalty = 0.28

            c.final_score = round(
                max(
                    0.0,
                    relevance
                    + source_priors.get(c.source_type, 0.05)
                    + 0.10 * ret_norm
                    + 0.06 * recency_score
                    - superseded_penalty,
                ),
                4,
            )

            # Complementary check: keep if it matches a rare uncovered query term.
            has_rare_term_hit = any(doc_freq.get(t, 0) <= 2 for t in matched_tokens)
            threshold = source_thresholds.get(c.source_type, 0.14)
            is_semantic_hit = sem_sim >= cfg.semantic_bypass_threshold
            if relevance < threshold and not is_semantic_hit and not (has_rare_term_hit and len(matched_tokens) >= 1 and relevance >= threshold * 0.65):
                c.selected = False
                c.decision_reason = "rejected_irrelevant"
                rejected_irrelevant += 1
                continue

            filtered.append(c)

        # ------------------------------------------------------------------
        # Step 3: Archive <-> Recent History overlap suppression
        # ------------------------------------------------------------------
        after_history_overlap: list[ContextCandidate] = []
        for c in filtered:
            if c.source_type == "conversation_archive" and retained_history:
                prov = c.metadata.get("provenance") if isinstance(c.metadata.get("provenance"), Mapping) else {}
                c_tokens = token_sets[c.candidate_id]
                # Check content containment in retained recent history.
                overlap_ratio = _containment(c_tokens, retained_history_tokens)
                start_idx = prov.get("sourceStartIndex")
                end_idx = prov.get("sourceEndIndex")
                conv_id = prov.get("conversationId")
                same_conv_positions = {
                    h.position
                    for h in retained_history
                    if conv_id and h.source_id == conv_id and h.position is not None
                }
                range_covered = (
                    isinstance(start_idx, int)
                    and not isinstance(start_idx, bool)
                    and isinstance(end_idx, int)
                    and not isinstance(end_idx, bool)
                    and any(start_idx <= pos <= end_idx for pos in same_conv_positions)
                )
                # Preserve archive if it contains numbers or decisions NOT in recent history.
                history_numbers = set().union(*(number_sets[h.candidate_id] for h in retained_history))
                adds_new_numbers = bool(number_sets[c.candidate_id] - history_numbers)
                if (range_covered or overlap_ratio >= cfg.archive_history_overlap_threshold) and not adds_new_numbers:
                    c.selected = False
                    c.decision_reason = "rejected_overlap_with_history"
                    overlap_with_history_removed += 1
                    continue
            after_history_overlap.append(c)

        # ------------------------------------------------------------------
        # Step 4: Exact & near-duplicate deduplication (preserves distinct facts!)
        # ------------------------------------------------------------------
        def _authority_key(item: ContextCandidate) -> tuple[int, float, int]:
            # Prefer document_rag over archive for identical factual text, then higher final_score, then richer text.
            authority = {"document_rag": 3, "user_profile": 2, "conversation_archive": 1}.get(item.source_type, 0)
            return (authority, item.final_score, len(item.effective_content()))

        dedup_order = sorted(after_history_overlap, key=_authority_key, reverse=True)
        unique_candidates: list[ContextCandidate] = []
        seen_hashes: dict[str, ContextCandidate] = {}

        for c in dedup_order:
            h = exact_hashes[c.candidate_id]
            if h in seen_hashes:
                kept = seen_hashes[h]
                c.selected = False
                c.duplicate_of = kept.candidate_id
                c.decision_reason = "rejected_exact_duplicate"
                duplicates_removed += 1
                continue

            # Near-duplicate check against already-kept candidates (never merge opposite negations or different numbers).
            is_near_dup = False
            c_tokens = token_sets[c.candidate_id]
            c_nums = number_sets[c.candidate_id]
            c_negs = negation_sets[c.candidate_id]
            for kept in unique_candidates:
                k_tokens = token_sets[kept.candidate_id]
                # Never collapse distinct profile keys across different categories unless exact match.
                if c.source_type == "user_profile" and kept.source_type == "user_profile":
                    if c.metadata.get("category") != kept.metadata.get("category"):
                        continue
                # Safety guards: different numbers or conflicting negation polarity => DISTINCT facts!
                if c_nums != number_sets[kept.candidate_id]:
                    continue
                if bool(c_negs) != bool(negation_sets[kept.candidate_id]):
                    continue
                jacc = _jaccard(c_tokens, k_tokens)
                small, large = (c_tokens, k_tokens) if len(c_tokens) <= len(k_tokens) else (k_tokens, c_tokens)
                cont = _containment(small, large)
                if jacc >= cfg.near_dup_jaccard_threshold or (len(small) >= 5 and cont >= cfg.near_dup_containment_threshold):
                    c.selected = False
                    c.duplicate_of = kept.candidate_id
                    c.decision_reason = "rejected_near_duplicate"
                    duplicates_removed += 1
                    is_near_dup = True
                    break
            if is_near_dup:
                continue

            seen_hashes[h] = c
            unique_candidates.append(c)

        # ------------------------------------------------------------------
        # Step 5: Greedy MMR-lite ranking & complementary selection
        # ------------------------------------------------------------------
        source_caps = {
            "document_rag": cfg.max_selected_documents,
            "conversation_archive": cfg.max_selected_archive,
            "user_profile": cfg.max_selected_profile,
        }
        selected_non_history: list[ContextCandidate] = []
        selected_counts: Counter[str] = Counter()
        covered_query_terms: set[str] = set()
        selected_doc_positions: dict[str, set[int]] = {}
        remaining = list(unique_candidates)
        deadline = started_at + (cfg.max_selection_ms / 1000.0)

        while remaining:
            # Soft runtime safety: if over budget, pick remaining top scores directly.
            if time.perf_counter() > deadline:
                remaining.sort(key=lambda x: x.final_score, reverse=True)
                for c in remaining:
                    if selected_counts[c.source_type] < source_caps.get(c.source_type, 4):
                        c.selected = True
                        c.decision_reason = "selected_deadline_fallback"
                        selected_non_history.append(c)
                        selected_counts[c.source_type] += 1
                    else:
                        c.selected = False
                        c.decision_reason = "rejected_source_cap"
                break

            best_idx = -1
            best_utility = -1e9
            for idx, c in enumerate(remaining):
                cap = source_caps.get(c.source_type, 4)
                if selected_counts[c.source_type] >= cap:
                    continue
                c_tokens = token_sets[c.candidate_id]
                new_query_terms = (c_tokens & query_tokens) - covered_query_terms
                coverage_bonus = (sum(idf[t] for t in new_query_terms) / total_query_idf) * 0.35 if query_tokens else 0.0

                # Small diversity bonus for contributing from a source not yet represented.
                source_diversity_bonus = 0.06 if selected_counts[c.source_type] == 0 else 0.0

                # Small bonus for adjacent chunk from the same document (narrative continuity).
                adjacency_bonus = 0.0
                if c.source_type == "document_rag" and c.source_id and c.position is not None:
                    seen_pos = selected_doc_positions.get(c.source_id, set())
                    if (c.position - 1) in seen_pos or (c.position + 1) in seen_pos:
                        adjacency_bonus = 0.05

                # Redundancy penalty vs already-selected candidates (reduced if it adds new query terms or numbers).
                max_sim = 0.0
                for s in selected_non_history:
                    sim = _jaccard(c_tokens, token_sets[s.candidate_id])
                    if sim > max_sim:
                        max_sim = sim
                novelty_shield = 0.5 if new_query_terms else 1.0
                redundancy_penalty = max_sim * 0.30 * novelty_shield

                utility = c.final_score + coverage_bonus + source_diversity_bonus + adjacency_bonus - redundancy_penalty
                if utility > best_utility:
                    best_utility = utility
                    best_idx = idx

            if best_idx < 0:
                for c in remaining:
                    c.selected = False
                    c.decision_reason = "rejected_source_cap"
                break

            chosen = remaining.pop(best_idx)
            chosen.selected = True
            chosen.final_score = round(best_utility, 4)
            chosen.decision_reason = "selected_ranked"
            selected_non_history.append(chosen)
            selected_counts[chosen.source_type] += 1
            covered_query_terms |= (token_sets[chosen.candidate_id] & query_tokens)
            if chosen.source_type == "document_rag" and chosen.source_id and chosen.position is not None:
                selected_doc_positions.setdefault(chosen.source_id, set()).add(chosen.position)

        # ------------------------------------------------------------------
        # Step 6: Safe sentence-level context trimming on oversized winners
        # ------------------------------------------------------------------
        trimmed_count = sum(1 for c in pool if c.was_trimmed)
        for c in selected_non_history:
            if c.source_type in {"user_profile", "system_notice"}:
                continue
            was_already_trimmed = c.was_trimmed
            trimmed_text, did_trim = _safe_trim_candidate(
                c,
                query_tokens=query_tokens,
                query_bigrams=query_bigrams,
                query_idents=query_idents,
                cfg=cfg,
            )
            if did_trim:
                c.trimmed_content = trimmed_text
                c.was_trimmed = True
                if not was_already_trimmed:
                    trimmed_count += 1

        selected_all = [*notices, *selected_non_history, *retained_history]
        selected_counts_by_source = dict(Counter(c.source_type for c in selected_all))
        selected_tokens_by_source = _sum_tokens_by_source(
            selected_all, use_effective=True, token_estimator=token_estimator
        )

        # Record lightweight per-candidate observability tokens without calling estimate().
        for c in pool:
            c.estimated_tokens = _approx_text_tokens(c.effective_content(), token_estimator)

        messages = assemble_selected_messages(
            system_prompt=system_prompt,
            current_query=query,
            selected_candidates=selected_all,
        )

        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
        diagnostics = SelectionDiagnostics(
            enabled=True,
            used_structured_candidates=used_structured,
            candidate_counts_by_source=candidate_counts_by_source,
            candidate_tokens_by_source=candidate_tokens_by_source,
            rejected_irrelevant_count=rejected_irrelevant,
            duplicates_removed_count=duplicates_removed,
            overlap_with_history_removed_count=overlap_with_history_removed,
            pool_truncated_count=pool_truncated,
            selected_count=len(selected_all),
            selected_counts_by_source=selected_counts_by_source,
            selected_tokens_by_source=selected_tokens_by_source,
            trimmed_count=trimmed_count,
            history_turns_total=history_turns_total,
            history_turns_retained=len(retained_turn_indices),
            selection_ms=elapsed_ms,
            candidate_decisions=[
                {
                    "id": c.candidate_id,
                    "source_type": c.source_type,
                    "selected": c.selected,
                    "reason": c.decision_reason,
                    "relevance_score": c.relevance_score,
                    "final_score": c.final_score,
                    "retrieval_score": c.retrieval_score,
                    "semantic_similarity": c.semantic_similarity,
                    "duplicate_of": c.duplicate_of,
                    "was_trimmed": c.was_trimmed,
                    "char_len": len(c.content),
                    "trimmed_char_len": len(c.effective_content()),
                }
                for c in pool
            ],
        )

        return SelectionResult(
            selected_candidates=selected_all,
            all_candidates=pool,
            messages=messages,
            diagnostics=diagnostics,
        )


smart_context_selector = SmartContextSelector()
