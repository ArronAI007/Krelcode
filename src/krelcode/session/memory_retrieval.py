"""Explainable memory recall scoring and optional hybrid adapters."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Mapping, Protocol, Sequence

from .memory_models import (
    MemoryEntry,
    MemoryOrigin,
    MemoryReviewState,
    MemoryStabilityLayer,
    memory_lifecycle_score,
)
from .memory_utils import normalize_memory_text


class MemoryBm25Port(Protocol):
    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]: ...


class MemoryVectorPort(Protocol):
    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]: ...


class MemoryRelationPort(Protocol):
    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]: ...


class LocalBm25MemoryAdapter:
    """Small deterministic BM25 implementation for local memory files."""

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = max(0.0, float(k1))
        self.b = max(0.0, min(float(b), 1.0))

    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]:
        terms = _tokens(query)
        if not terms or not entries:
            return {}
        documents = [
            _tokens(_entry_search_text(entry)) for entry in entries]
        average_length = (
            sum(len(item) for item in documents) / len(documents)
            if documents else 0.0
        ) or 1.0
        document_frequency = {
            term: sum(1 for document in documents if term in document)
            for term in set(terms)
        }
        raw: dict[str, float] = {}
        for entry, document in zip(entries, documents):
            frequency = Counter(document)
            score = 0.0
            for term in terms:
                tf = frequency.get(term, 0)
                if not tf:
                    continue
                df = document_frequency.get(term, 0)
                idf = math.log(1.0 + (
                    len(documents) - df + 0.5) / (df + 0.5))
                denominator = tf + self.k1 * (
                    1.0 - self.b
                    + self.b * len(document) / average_length
                )
                score += idf * tf * (self.k1 + 1.0) / denominator
            if score:
                raw[entry.id] = score
        maximum = max(raw.values(), default=0.0)
        return {
            key: (value / maximum if maximum > 0 else 0.0)
            for key, value in raw.items()
        }


class LocalTokenVectorMemoryAdapter:
    """Deterministic optional adapter; not a semantic embedding model."""

    def __init__(self, *, model_version: str = "local-token-v1") -> None:
        self.model_version = model_version

    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]:
        query_vector = Counter(_tokens(query))
        if not query_vector:
            return {}
        output: dict[str, float] = {}
        query_norm = math.sqrt(sum(
            value * value for value in query_vector.values())) or 1.0
        for entry in entries:
            document = Counter(_tokens(_entry_search_text(entry)))
            if not document:
                continue
            numerator = sum(
                value * document.get(term, 0)
                for term, value in query_vector.items()
            )
            document_norm = math.sqrt(sum(
                value * value for value in document.values())) or 1.0
            score = numerator / (query_norm * document_norm)
            if score > 0:
                output[entry.id] = min(1.0, score)
        return output


class LocalEntityRelationMemoryAdapter:
    """Boost explicit topic/tag/relation matches without a graph database."""

    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]:
        terms = set(_tokens(query))
        if not terms:
            return {}
        output: dict[str, float] = {}
        for entry in entries:
            values = {
                *_tokens(entry.topic),
                *(tag.casefold() for tag in entry.tags),
            }
            overlap = len(terms & values)
            if overlap:
                output[entry.id] = min(1.0, overlap / max(1, len(terms)))
        return output


class ProjectSemanticGraphMemoryAdapter:
    """Use project entities and relations to expand memory candidates."""

    def __init__(self, graph: object) -> None:
        self.graph = graph

    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]:
        query_terms = set(_tokens(query))
        if not query_terms:
            return {}
        entities_method = getattr(self.graph, "entities", None)
        neighbors_method = getattr(self.graph, "neighbors", None)
        if not callable(entities_method):
            return {}
        try:
            entities = tuple(entities_method())
        except Exception:
            return {}
        matched_entities = [
            entity for entity in entities
            if set(_tokens(str(getattr(entity, "name", "")))) & query_terms
        ]
        related = list(matched_entities)
        if callable(neighbors_method):
            for entity in matched_entities:
                try:
                    related.extend(neighbors_method(
                        str(getattr(entity, "entity_id", "")),
                        depth=2,
                    ))
                except Exception:
                    continue
        related_terms: set[str] = set()
        for entity in related:
            related_terms.update(_tokens(str(
                getattr(entity, "name", ""))))
        if not related_terms:
            return {}
        output: dict[str, float] = {}
        for entry in entries:
            entry_terms = set(_tokens(_entry_search_text(entry)))
            overlap = entry_terms & related_terms
            if overlap:
                output[entry.id] = min(
                    1.0,
                    len(overlap) / max(1, len(related_terms)),
                )
        return output


@dataclass(frozen=True)
class MemoryScoreBreakdown:
    lexical_score: float = 0.0
    bm25_score: float = 0.0
    vector_score: float = 0.0
    relation_score: float = 0.0
    stability_score: float = 0.0
    decay_score: float = 0.0
    lifecycle_score: float = 0.0
    review_penalty: float = 0.0
    final_score: float = 0.0
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "lexical_score": self.lexical_score,
            "bm25_score": self.bm25_score,
            "vector_score": self.vector_score,
            "relation_score": self.relation_score,
            "stability_score": self.stability_score,
            "decay_score": self.decay_score,
            "lifecycle_score": self.lifecycle_score,
            "review_penalty": self.review_penalty,
            "final_score": self.final_score,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class MemorySearchHit:
    entry: MemoryEntry
    score: MemoryScoreBreakdown


@dataclass(frozen=True)
class MemoryRetrievalAdapters:
    bm25: MemoryBm25Port | None = field(
        default_factory=LocalBm25MemoryAdapter)
    vector: MemoryVectorPort | None = None
    relation: MemoryRelationPort | None = field(
        default_factory=LocalEntityRelationMemoryAdapter)


def score_memory_entry(
    entry: MemoryEntry,
    *,
    query: str,
    bm25_score: float = 0.0,
    vector_score: float = 0.0,
    relation_score: float = 0.0,
    now: float | None = None,
) -> MemoryScoreBreakdown:
    normalized_query = normalize_memory_text(query)
    terms = _tokens(query)
    haystack = normalize_memory_text(_entry_search_text(entry))
    lexical = 0.0
    reasons: list[str] = []
    if not normalized_query:
        lexical = 1.0
        reasons.append("empty-query")
    else:
        if normalized_query in haystack:
            lexical += 0.7
            reasons.append("exact-phrase")
        if terms:
            matched = sum(1 for term in set(terms) if term in haystack)
            coverage = matched / len(set(terms))
            lexical += coverage * 0.3
            if matched:
                reasons.append(f"term-coverage={matched}/{len(set(terms))}")
        lexical = min(1.0, lexical)
    layer = MemoryStabilityLayer(entry.stability_layer)
    stability = {
        MemoryStabilityLayer.PROFILE: 0.25,
        MemoryStabilityLayer.PROJECT_POLICY: 0.3,
        MemoryStabilityLayer.EVENT_PREFERENCE: 0.1,
        MemoryStabilityLayer.UNSPECIFIED: 0.0,
    }[layer]
    if stability:
        reasons.append(f"stability={layer.value}")
    decay = _layer_decay(entry, layer=layer, now=now)
    lifecycle = max(
        -2.0,
        min(5.0, memory_lifecycle_score(entry, now=now)),
    )
    review_penalty = (
        0.25
        if MemoryReviewState(entry.review_state)
        is MemoryReviewState.NEEDS_REVIEW
        else 0.0
    )
    origin_bonus = (
        0.05 if MemoryOrigin(entry.origin) is MemoryOrigin.USER_EXPLICIT
        else 0.0
    )
    final = (
        lexical * 0.35
        + float(bm25_score) * 0.2
        + float(vector_score) * 0.15
        + float(relation_score) * 0.1
        + stability
        + decay * 0.1
        + (lifecycle / 5.0) * 0.1
        + origin_bonus
        - review_penalty
    )
    if entry.pinned:
        final += 1.0
        reasons.append("pinned")
    if bm25_score:
        reasons.append("bm25")
    if vector_score:
        reasons.append("vector")
    if relation_score:
        reasons.append("relation")
    return MemoryScoreBreakdown(
        lexical_score=round(lexical, 6),
        bm25_score=round(float(bm25_score), 6),
        vector_score=round(float(vector_score), 6),
        relation_score=round(float(relation_score), 6),
        stability_score=round(stability + origin_bonus, 6),
        decay_score=round(decay, 6),
        lifecycle_score=round(lifecycle, 6),
        review_penalty=round(review_penalty, 6),
        final_score=round(final, 6),
        reasons=tuple(reasons),
    )


def _entry_search_text(entry: MemoryEntry) -> str:
    return " ".join((
        entry.text,
        *entry.tags,
        str(entry.kind),
        str(entry.memory_type),
        str(entry.memory_class),
        entry.topic,
        entry.why,
        entry.how_to_apply,
        entry.applicability,
    ))


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(
        token.casefold()
        for token in re.findall(
            r"[a-z0-9_.:/-]{2,}|[\u4e00-\u9fff]{2,}",
            normalize_memory_text(value),
        )
    )


def _layer_decay(
    entry: MemoryEntry,
    *,
    layer: MemoryStabilityLayer,
    now: float | None,
) -> float:
    timestamp = entry.last_used_at or entry.updated_at or entry.created_at
    if not timestamp:
        return 0.0
    try:
        observed = datetime.fromisoformat(timestamp).timestamp()
    except (TypeError, ValueError):
        return 0.0
    current = now if now is not None else datetime.now(
        timezone.utc).timestamp()
    age_days = max(0.0, current - observed) / 86_400.0
    tau = {
        MemoryStabilityLayer.PROFILE: 365.0,
        MemoryStabilityLayer.PROJECT_POLICY: 180.0,
        MemoryStabilityLayer.EVENT_PREFERENCE: 14.0,
        MemoryStabilityLayer.UNSPECIFIED: 30.0,
    }[layer]
    return math.exp(-age_days / tau)


__all__ = [
    "LocalBm25MemoryAdapter",
    "LocalEntityRelationMemoryAdapter",
    "LocalTokenVectorMemoryAdapter",
    "ProjectSemanticGraphMemoryAdapter",
    "MemoryBm25Port",
    "MemoryRelationPort",
    "MemoryRetrievalAdapters",
    "MemoryScoreBreakdown",
    "MemorySearchHit",
    "MemoryVectorPort",
    "score_memory_entry",
]
