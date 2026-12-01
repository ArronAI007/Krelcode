"""Deterministic local retrieval adapters and pluggable hybrid search."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

from ..contracts.state_objects import (
    HybridSearchPort,
    VectorIndexPort,
)


@dataclass(frozen=True)
class _VectorRecord:
    object_id: str
    text: str
    metadata: Mapping[str, object]


class LocalDeterministicVectorIndex(VectorIndexPort):
    """Small local fallback; not a semantic embedding implementation."""

    def __init__(self, *, embedding_model_version: str = "local-token-v1"):
        self.embedding_model_version = embedding_model_version
        self._records: dict[str, _VectorRecord] = {}

    def upsert(
        self,
        object_id: str,
        text: str,
        metadata: Mapping[str, object],
    ) -> None:
        self._records[str(object_id)] = _VectorRecord(
            object_id=str(object_id),
            text=str(text or ""),
            metadata=dict(metadata),
        )

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        query_tokens = _tokens(query)
        results: list[dict[str, object]] = []
        for record in self._records.values():
            if not _matches(record.metadata, filters):
                continue
            tokens = _tokens(record.text)
            overlap = len(query_tokens & tokens)
            score = overlap / max(1, len(query_tokens | tokens))
            if score <= 0:
                continue
            results.append({
                "object_id": record.object_id,
                "score": score,
                "text": record.text,
                "metadata": dict(record.metadata),
                "embedding_model_version": self.embedding_model_version,
                "digest": hashlib.sha256(
                    record.text.encode("utf-8")).hexdigest(),
            })
        return tuple(sorted(
            results,
            key=lambda item: (
                -_float_value(item["score"]),
                str(item["object_id"]),
            ),
        )[:max(1, int(limit))])

    def delete(self, object_id: str) -> bool:
        return self._records.pop(str(object_id or ""), None) is not None


class LocalHybridSearchAdapter(HybridSearchPort):
    def __init__(
        self,
        *,
        lexical_search: Callable[
            [str, Mapping[str, object] | None, int],
            tuple[Mapping[str, object], ...],
        ],
        vector_index: VectorIndexPort | None = None,
    ) -> None:
        self.lexical_search = lexical_search
        self.vector_index = vector_index

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        lexical = self.lexical_search(query, filters, limit)
        vector = (
            self.vector_index.search(
                query, limit=limit, filters=filters)
            if self.vector_index is not None else ()
        )
        lexical_ids = tuple(
            object_id
            for item in lexical
            if (object_id := str(
                item.get("object_id") or item.get("id") or ""))
        )
        vector_ids = tuple(
            object_id
            for item in vector
            if (object_id := str(item.get("object_id") or ""))
        )
        scores = reciprocal_rank_fusion(
            (lexical_ids, vector_ids),
            rank_constant=60,
        )
        records: dict[str, Mapping[str, object]] = {}
        for item in lexical:
            object_id = str(item.get("object_id") or item.get("id") or "")
            if object_id:
                records[object_id] = item
        for item in vector:
            object_id = str(item.get("object_id") or "")
            if object_id:
                records.setdefault(object_id, item)
        return tuple(
            {**records[object_id], "hybrid_score": score}
            for object_id, score in sorted(
                scores.items(), key=lambda item: -item[1]
            )[:max(1, int(limit))]
        )


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[str]],
    *,
    rank_constant: int = 60,
) -> dict[str, float]:
    """Fuse ordered candidate IDs without comparing heterogeneous scores."""
    offset = max(1, int(rank_constant))
    scores: dict[str, float] = {}
    for ranking in rankings:
        seen: set[str] = set()
        for rank, object_id in enumerate(ranking, start=1):
            if not object_id or object_id in seen:
                continue
            seen.add(object_id)
            scores[object_id] = scores.get(object_id, 0.0) + 1.0 / (
                offset + rank)
    return scores


def _tokens(text: str) -> set[str]:
    return {
        token for token in str(text or "").lower().replace(
            "_", " ").replace("-", " ").split()
        if token
    }


def _matches(
    metadata: Mapping[str, object],
    filters: Mapping[str, object] | None,
) -> bool:
    return all(
        metadata.get(str(key)) == value
        for key, value in (filters or {}).items()
    )


def _float_value(value: object) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "LocalDeterministicVectorIndex",
    "LocalHybridSearchAdapter",
    "reciprocal_rank_fusion",
]
