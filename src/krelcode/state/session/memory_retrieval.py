"""Explainable memory recall scoring and optional hybrid adapters."""

from __future__ import annotations

import hashlib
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
from .memory_time_utils import (
    DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR,
    DEFAULT_MEMORY_TTL_SECONDS,
    memory_freshness,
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
    """Boost topic/tag/code-entity matches without a graph database."""

    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]:
        terms = _entity_terms(query)
        if not terms:
            return {}
        output: dict[str, float] = {}
        for entry in entries:
            values = _entity_terms(" ".join((entry.topic, *entry.tags)))
            values.update(_entry_entity_tokens(entry))
            overlap = len(terms & values)
            if overlap:
                output[entry.id] = min(1.0, overlap / max(1, len(terms)))
        return output


class LocalHashingEmbeddingMemoryAdapter:
    """Deterministic offline character n-gram embedding cosine adapter."""

    def __init__(self, *, dimensions: int = 256, ngram: int = 3) -> None:
        self.dimensions = max(32, int(dimensions))
        self.ngram = max(2, int(ngram))

    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]:
        query_vector = self._embed(query)
        if not any(query_vector):
            return {}
        output: dict[str, float] = {}
        for entry in entries:
            document = self._embed(_entry_search_text(entry))
            dot = sum(a * b for a, b in zip(query_vector, document))
            qn = math.sqrt(sum(a * a for a in query_vector)) or 1.0
            dn = math.sqrt(sum(b * b for b in document)) or 1.0
            score = dot / (qn * dn)
            if score > 0:
                output[entry.id] = min(1.0, score)
        return output

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        normalized = normalize_memory_text(text)
        if not normalized:
            return vector
        size = min(self.ngram, len(normalized))
        for index in range(0, max(0, len(normalized) - size + 1)):
            gram = normalized[index:index + size]
            digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=4).digest()
            vector[int.from_bytes(digest, "big") % self.dimensions] += 1.0
        return vector


class MemoryEmbeddingPort(Protocol):
    @property
    def model_version(self) -> str: ...

    def embed_texts(
        self,
        texts: Sequence[str],
    ) -> tuple[tuple[float, ...], ...]: ...


class RemoteEmbeddingMemoryAdapter:
    """Optional remote embedding adapter with bounded cache and fallback."""

    def __init__(
        self,
        embedder: MemoryEmbeddingPort,
        *,
        max_cache_entries: int = 512,
    ) -> None:
        self.embedder = embedder
        self.max_cache_entries = max(32, int(max_cache_entries))
        self._cache: dict[str, tuple[float, ...]] = {}

    def score(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
    ) -> Mapping[str, float]:
        normalized_query = str(query or "").strip()
        if not normalized_query or not entries:
            return {}
        keys: list[str] = []
        missing_texts: list[str] = []
        missing_keys: list[str] = []
        for entry in entries:
            text = _entry_search_text(entry)
            key = f"{entry.id}:{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"
            keys.append(key)
            if key not in self._cache:
                missing_keys.append(key)
                missing_texts.append(text)
        try:
            if missing_keys:
                vectors = self.embedder.embed_texts(missing_texts)
                if len(vectors) != len(missing_keys):
                    return {}
                for key, vector in zip(missing_keys, vectors):
                    if not vector:
                        return {}
                    self._cache[key] = tuple(float(value) for value in vector)
                self._trim_cache()
            query_vectors = self.embedder.embed_texts([normalized_query])
        except Exception:
            return {}
        if not query_vectors or not query_vectors[0]:
            return {}
        query_vector = query_vectors[0]
        output: dict[str, float] = {}
        for entry, key in zip(entries, keys):
            document = self._cache.get(key)
            if document is None or len(document) != len(query_vector):
                continue
            similarity = _cosine_similarity(query_vector, document)
            if similarity > 0:
                output[entry.id] = min(1.0, similarity)
        return output

    def _trim_cache(self) -> None:
        while len(self._cache) > self.max_cache_entries:
            self._cache.pop(next(iter(self._cache)))


def _cosine_similarity(
    left: Sequence[float],
    right: Sequence[float],
) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left)) or 1.0
    right_norm = math.sqrt(sum(b * b for b in right)) or 1.0
    return dot / (left_norm * right_norm)


def reciprocal_rank_fusion(
    rankings: Sequence[Mapping[str, float]],
    *,
    k: float = 60.0,
) -> dict[str, float]:
    """Fuse independent score maps by rank (RRF), normalized to [0, 1]."""
    fused: dict[str, float] = {}
    offset = max(0.0, float(k))
    for scores in rankings:
        ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        for rank, (entry_id, _value) in enumerate(ordered, 1):
            fused[entry_id] = fused.get(entry_id, 0.0) + 1.0 / (offset + rank)
    maximum = max(fused.values(), default=0.0)
    if maximum <= 0:
        return {}
    return {
        entry_id: round(value / maximum, 6)
        for entry_id, value in fused.items()
    }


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
    rrf_score: float = 0.0
    rerank_score: float = 0.0
    final_score: float = 0.0
    reasons: tuple[str, ...] = ()
    semantic_relevance_score: float = 0.0
    ttl_expired: bool = False
    ttl_age_seconds: float = 0.0
    ttl_downweight: float = 1.0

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
            "rrf_score": self.rrf_score,
            "rerank_score": self.rerank_score,
            "semantic_relevance_score": self.semantic_relevance_score,
            "ttl_expired": self.ttl_expired,
            "ttl_age_seconds": self.ttl_age_seconds,
            "ttl_downweight": self.ttl_downweight,
            "final_score": self.final_score,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class MemorySearchHit:
    entry: MemoryEntry
    score: MemoryScoreBreakdown


class MemoryRerankerPort(Protocol):
    def rerank(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
        scores: Mapping[str, "MemoryScoreBreakdown"],
        *,
        now: float | None = None,
    ) -> Mapping[str, float]: ...


@dataclass(frozen=True)
class DeterministicMemoryReranker:
    """Explainable deterministic reranker over attention/freshness/authority."""

    def rerank(
        self,
        query: str,
        entries: Sequence[MemoryEntry],
        scores: Mapping[str, "MemoryScoreBreakdown"],
        *,
        now: float | None = None,
    ) -> Mapping[str, float]:
        if not query.strip():
            return {}
        output: dict[str, float] = {}
        for entry in entries:
            score = scores.get(entry.id)
            if score is None:
                continue
            relevance = min(1.0, max(0.0, (
                score.lexical_score * 0.35
                + score.bm25_score * 0.20
                + score.vector_score * 0.15
                + score.relation_score * 0.10
                + score.rrf_score * 0.10
            ) / 0.90))
            confidence = max(0.0, min(1.0, float(entry.confidence)))
            freshness = max(0.0, min(1.0, float(score.decay_score)))
            lifecycle = max(0.0, min(1.0, float(score.lifecycle_score) / 3.0))
            origin = {
                MemoryOrigin.USER_EXPLICIT: 1.0,
                MemoryOrigin.BUSINESS_FACT: 0.8,
                MemoryOrigin.AGENT_INFERRED: 0.6,
            }.get(MemoryOrigin(entry.origin), 0.5)
            verification = 1.0 if entry.last_verified_at else 0.0
            penalty = (
                0.15 if MemoryReviewState(entry.review_state)
                is MemoryReviewState.NEEDS_REVIEW else 0.0
            )
            value = (
                relevance * 0.45
                + confidence * 0.15
                + freshness * 0.15
                + lifecycle * 0.10
                + origin * 0.08
                + verification * 0.07
                - penalty
            )
            ttl_factor = max(0.0, min(1.0, float(score.ttl_downweight)))
            value = max(0.0, min(1.0, value)) * ttl_factor
            output[entry.id] = round(value, 6)
        return output


@dataclass(frozen=True)
class MemoryRetrievalAdapters:
    bm25: MemoryBm25Port | None = field(
        default_factory=LocalBm25MemoryAdapter)
    vector: MemoryVectorPort | None = None
    relation: MemoryRelationPort | None = field(
        default_factory=LocalEntityRelationMemoryAdapter)
    reranker: MemoryRerankerPort | None = field(
        default_factory=DeterministicMemoryReranker)


def score_memory_entry(
    entry: MemoryEntry,
    *,
    query: str,
    bm25_score: float = 0.0,
    vector_score: float = 0.0,
    relation_score: float = 0.0,
    rrf_score: float = 0.0,
    rerank_score: float = 0.0,
    now: float | None = None,
    ttl_seconds: float = DEFAULT_MEMORY_TTL_SECONDS,
    ttl_downweight_factor: float = DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR,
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
    semantic_relevance = min(1.0, max(0.0, (
        lexical * 0.35
        + float(bm25_score) * 0.20
        + float(vector_score) * 0.15
        + float(relation_score) * 0.10
        + float(rrf_score) * 0.10
    ) / 0.90))
    freshness = memory_freshness(
        entry,
        now=now,
        ttl_seconds=ttl_seconds,
        downweight_factor=ttl_downweight_factor,
    )
    final = (
        lexical * 0.35
        + float(bm25_score) * 0.2
        + float(vector_score) * 0.15
        + float(relation_score) * 0.1
        + stability
        + decay * 0.1
        + (lifecycle / 5.0) * 0.1
        + float(rrf_score) * 0.1
        + float(rerank_score) * 0.05
        + origin_bonus
        - review_penalty
    )
    if entry.pinned:
        final += 1.0
        reasons.append("pinned")
    if freshness.expired:
        final *= freshness.downweight_factor
        reasons.append(f"ttl-expired:{freshness.age_days:.1f}d")
    if bm25_score:
        reasons.append("bm25")
    if vector_score:
        reasons.append("vector")
    if relation_score:
        reasons.append("relation")
    if rrf_score:
        reasons.append("rrf")
    if rerank_score:
        reasons.append("rerank")
    return MemoryScoreBreakdown(
        lexical_score=round(lexical, 6),
        bm25_score=round(float(bm25_score), 6),
        vector_score=round(float(vector_score), 6),
        relation_score=round(float(relation_score), 6),
        stability_score=round(stability + origin_bonus, 6),
        decay_score=round(decay, 6),
        lifecycle_score=round(lifecycle, 6),
        review_penalty=round(review_penalty, 6),
        rrf_score=round(float(rrf_score), 6),
        rerank_score=round(float(rerank_score), 6),
        final_score=round(final, 6),
        reasons=tuple(reasons),
        semantic_relevance_score=round(semantic_relevance, 6),
        ttl_expired=bool(freshness.expired),
        ttl_age_seconds=round(freshness.age_seconds, 3),
        ttl_downweight=round(freshness.downweight_factor, 6),
    )


def rank_memory_entries(
    entries: Sequence[MemoryEntry],
    *,
    query: str,
    adapters: MemoryRetrievalAdapters,
    now: float | None = None,
    ttl_seconds: float = DEFAULT_MEMORY_TTL_SECONDS,
    ttl_downweight_factor: float = DEFAULT_MEMORY_TTL_DOWNWEIGHT_FACTOR,
) -> tuple[MemorySearchHit, ...]:
    bm25_scores = adapter_scores(adapters.bm25, query, entries)
    vector_scores = adapter_scores(adapters.vector, query, entries)
    relation_scores = adapter_scores(adapters.relation, query, entries)
    rrf_scores = reciprocal_rank_fusion(
        (bm25_scores, vector_scores, relation_scores))
    preliminary: list[tuple[MemoryEntry, MemoryScoreBreakdown]] = []
    for entry in entries:
        score = score_memory_entry(
            entry,
            query=query,
            bm25_score=bm25_scores.get(entry.id, 0.0),
            vector_score=vector_scores.get(entry.id, 0.0),
            relation_score=relation_scores.get(entry.id, 0.0),
            rrf_score=rrf_scores.get(entry.id, 0.0),
            now=now,
            ttl_seconds=ttl_seconds,
            ttl_downweight_factor=ttl_downweight_factor,
        )
        if query:
            relevance = (
                score.lexical_score + score.bm25_score
                + score.vector_score + score.relation_score
            )
            if relevance <= 0:
                continue
        preliminary.append((entry, score))
    rerank_scores: Mapping[str, float] = {}
    rerank = getattr(adapters.reranker, "rerank", None)
    if callable(rerank) and preliminary and query:
        try:
            rerank_scores = rerank(
                query,
                [entry for entry, _score in preliminary],
                {entry.id: score for entry, score in preliminary},
                now=now,
            )
        except Exception:
            rerank_scores = {}
    ranked: list[MemorySearchHit] = []
    for entry, _preliminary in preliminary:
        score = score_memory_entry(
            entry,
            query=query,
            bm25_score=bm25_scores.get(entry.id, 0.0),
            vector_score=vector_scores.get(entry.id, 0.0),
            relation_score=relation_scores.get(entry.id, 0.0),
            rrf_score=rrf_scores.get(entry.id, 0.0),
            rerank_score=float(rerank_scores.get(entry.id, 0.0)),
            now=now,
            ttl_seconds=ttl_seconds,
            ttl_downweight_factor=ttl_downweight_factor,
        )
        ranked.append(MemorySearchHit(entry=entry, score=score))
    ranked.sort(
        key=lambda hit: (hit.score.final_score, hit.entry.updated_at),
        reverse=True,
    )
    return tuple(ranked)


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
        *(str(anchor.entity_id) for anchor in entry.code_entities),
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


def _entity_terms(value: str) -> set[str]:
    return {
        token for token in re.findall(
            r"[a-z0-9\u4e00-\u9fff]{2,}",
            normalize_memory_text(value).casefold(),
        )
    }


def _entry_entity_tokens(entry: MemoryEntry) -> set[str]:
    tokens: set[str] = set()
    for anchor in entry.code_entities:
        tokens.update(_entity_terms(anchor.entity_id))
        tokens.update(_entity_terms(anchor.entity_type))
    for key in ("entities", "aliases"):
        raw = entry.metadata.get(key)
        if isinstance(raw, (list, tuple, set, frozenset)):
            for item in raw:
                tokens.update(_entity_terms(str(item)))
    return tokens


def adapter_scores(
    adapter: object | None,
    query: str,
    entries: Sequence[MemoryEntry],
) -> Mapping[str, float]:
    score = getattr(adapter, "score", None)
    if not callable(score):
        return {}
    try:
        result = score(query, entries)
    except Exception:
        return {}
    if not isinstance(result, Mapping):
        return {}
    return {
        str(key): max(0.0, min(1.0, float(value)))
        for key, value in result.items()
    }


__all__ = [
    "LocalBm25MemoryAdapter",
    "LocalEntityRelationMemoryAdapter",
    "LocalHashingEmbeddingMemoryAdapter",
    "LocalTokenVectorMemoryAdapter",
    "DeterministicMemoryReranker",
    "MemoryEmbeddingPort",
    "MemoryRerankerPort",
    "RemoteEmbeddingMemoryAdapter",
    "adapter_scores",
    "reciprocal_rank_fusion",
    "ProjectSemanticGraphMemoryAdapter",
    "MemoryBm25Port",
    "MemoryRelationPort",
    "MemoryRetrievalAdapters",
    "MemoryScoreBreakdown",
    "MemorySearchHit",
    "MemoryVectorPort",
    "rank_memory_entries",
    "score_memory_entry",
]
