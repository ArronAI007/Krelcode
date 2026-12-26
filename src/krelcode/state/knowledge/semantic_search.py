"""Semantic vector build and query scoring for the local Knowledge index."""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping, Sequence

from krelcode.contracts.knowledge import KnowledgeChunk, KnowledgeDocument
from krelcode.contracts.knowledge_index import KnowledgeIndexState, SemanticEmbeddingPort
from krelcode.contracts.knowledge_query import KnowledgeAccessScope
from .chunking import chunk_search_text
from .index_state import KnowledgeCandidate, normalized_vector


def build_chunk_vectors(
    *,
    previous_state: KnowledgeIndexState,
    previous_vectors: Mapping[str, tuple[float, ...]],
    chunks: Sequence[KnowledgeChunk],
    document_by_id: Mapping[str, KnowledgeDocument],
    model: SemanticEmbeddingPort | None,
    model_version: str,
    issues: list[str],
) -> dict[str, tuple[float, ...]]:
    vectors: dict[str, tuple[float, ...]] = {}
    pending: list[KnowledgeChunk] = []
    can_reuse = previous_state.embedding_model_version == model_version
    for chunk in chunks:
        previous_vector = previous_vectors.get(chunk.chunk_id)
        if can_reuse and previous_vector:
            vectors[chunk.chunk_id] = previous_vector
        else:
            pending.append(chunk)
    if model is None or not pending:
        return vectors
    try:
        embedded = model.embed_texts(tuple(
            chunk_search_text(chunk, document_by_id[chunk.document_id])
            for chunk in pending
        ))
    except Exception as exc:
        issues.append(f"embedding:{type(exc).__name__}")
        return vectors
    if len(embedded) != len(pending):
        issues.append("embedding:response-count-mismatch")
        return vectors
    dimension = 0
    for chunk, raw_vector in zip(pending, embedded):
        vector = normalized_vector(raw_vector)
        if not vector:
            issues.append("embedding:invalid-vector")
            continue
        if dimension and len(vector) != dimension:
            issues.append("embedding:inconsistent-dimension")
            continue
        dimension = len(vector)
        vectors[chunk.chunk_id] = vector
    return vectors


def semantic_scores(
    *,
    model: SemanticEmbeddingPort | None,
    query: str,
    candidates: Sequence[KnowledgeCandidate],
    vectors_by_chunk_id: Mapping[str, tuple[float, ...]],
    access_scope: KnowledgeAccessScope | None = None,
) -> tuple[dict[str, float], str]:
    if model is None or not candidates:
        return {}, ""
    visible_candidates = tuple(
        candidate for candidate in candidates
        if access_scope is None
        or access_scope.allows_document(candidate.document)
    )
    if not visible_candidates:
        return {}, ""
    try:
        embedded = model.embed_texts((query,))
    except Exception as exc:
        return {}, f"embedding-query:{type(exc).__name__}"
    if len(embedded) != 1:
        return {}, "embedding-query:response-count-mismatch"
    query_vector = normalized_vector(embedded[0])
    if not query_vector:
        return {}, "embedding-query:invalid-vector"
    scores: dict[str, float] = {}
    for candidate in visible_candidates:
        vector = vectors_by_chunk_id.get(candidate.chunk.chunk_id)
        if not vector or len(vector) != len(query_vector):
            continue
        score = sum(
            left * right
            for left, right in zip(query_vector, vector)
        )
        if score > 0:
            scores[candidate.chunk.chunk_id] = min(1.0, score)
    return scores, ""


def bind_embedding_version(
    chunk: KnowledgeChunk,
    model_version: str,
) -> KnowledgeChunk:
    if chunk.metadata.get("embedding_model_version") == model_version:
        return chunk
    return replace(
        chunk,
        metadata={
            **dict(chunk.metadata),
            "embedding_model_version": model_version,
        },
    )


__all__ = [
    "bind_embedding_version",
    "build_chunk_vectors",
    "semantic_scores",
]
