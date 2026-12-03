"""Immutable Knowledge index snapshot and lifecycle helpers."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, Sequence

from krelcode.contracts.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeFreshness,
    KnowledgeIndexStatus,
)
from krelcode.contracts.knowledge_index import KnowledgeIndexState
from ..contracts.derived_view import (
    DerivedViewKind,
    DerivedViewStatus,
    DerivedViewWatermark,
)

PARSER_VERSION = "local-text-v1"
CHUNKER_VERSION = "structured-heading-v2"
EMBEDDING_MODEL_VERSION = "disabled"


@dataclass(frozen=True)
class KnowledgeSnapshot:
    documents: tuple[KnowledgeDocument, ...]
    chunks: tuple[KnowledgeChunk, ...]
    document_by_id: Mapping[str, KnowledgeDocument]
    chunks_by_document_id: Mapping[str, tuple[KnowledgeChunk, ...]]
    vectors_by_chunk_id: Mapping[str, tuple[float, ...]]
    state: KnowledgeIndexState

    @classmethod
    def empty(cls) -> "KnowledgeSnapshot":
        return cls(
            documents=(),
            chunks=(),
            document_by_id=MappingProxyType({}),
            chunks_by_document_id=MappingProxyType({}),
            vectors_by_chunk_id=MappingProxyType({}),
            state=KnowledgeIndexState(
                status=KnowledgeIndexStatus.EMPTY,
                parser_version=PARSER_VERSION,
                chunker_version=CHUNKER_VERSION,
                embedding_model_version=EMBEDDING_MODEL_VERSION,
            ),
        )


@dataclass(frozen=True)
class KnowledgeCandidate:
    document: KnowledgeDocument
    chunk: KnowledgeChunk
    freshness: KnowledgeFreshness
    access_reason: str
    lexical_score: float
    matched_terms: tuple[str, ...]
    instruction_risk: bool
    query_trace: str


def documents_by_source(
    documents: Sequence[KnowledgeDocument],
) -> dict[str, tuple[KnowledgeDocument, ...]]:
    grouped: dict[str, list[KnowledgeDocument]] = {}
    for document in documents:
        grouped.setdefault(document.source_id, []).append(document)
    return {
        source_id: tuple(items)
        for source_id, items in grouped.items()
    }


def deduplicate_documents(
    documents: Sequence[KnowledgeDocument],
) -> tuple[
    tuple[KnowledgeDocument, ...],
    frozenset[str],
]:
    selected: dict[str, KnowledgeDocument] = {}
    for document in documents:
        selected.setdefault(document.document_id, document)
    ordered = tuple(sorted(
        selected.values(),
        key=lambda item: (
            item.source_id,
            item.uri,
            item.document_id,
        ),
    ))
    return ordered, frozenset(selected)


def deduplicate_chunks(
    chunks: Sequence[KnowledgeChunk],
    document_ids: set[str] | frozenset[str],
) -> tuple[KnowledgeChunk, ...]:
    selected: dict[str, KnowledgeChunk] = {}
    for chunk in chunks:
        if chunk.document_id not in document_ids:
            continue
        selected.setdefault(chunk.chunk_id, chunk)
    return tuple(sorted(
        selected.values(),
        key=lambda item: (item.document_id, item.ordinal, item.chunk_id),
    ))


def chunks_by_document(
    chunks: Sequence[KnowledgeChunk],
) -> dict[str, tuple[KnowledgeChunk, ...]]:
    grouped: dict[str, list[KnowledgeChunk]] = {}
    for chunk in chunks:
        grouped.setdefault(chunk.document_id, []).append(chunk)
    return {
        document_id: tuple(items)
        for document_id, items in grouped.items()
    }


def source_watermark(
    documents: Sequence[KnowledgeDocument],
    *,
    parser_version: str,
    chunker_version: str,
    embedding_model_version: str,
) -> str:
    digest = hashlib.sha256()
    digest.update(
        f"parser={parser_version}\n"
        f"chunker={chunker_version}\n"
        f"embedding={embedding_model_version}\n".encode("utf-8")
    )
    for document in sorted(
        documents,
        key=lambda item: (
            item.source_id,
            item.uri,
            item.document_id,
        ),
    ):
        digest.update(
            f"{document.source_id}\0{document.uri}\0"
            f"{document.digest}\0{document.version.version}\n".encode("utf-8")
        )
    return digest.hexdigest()


def normalized_vector(
    values: Sequence[float],
) -> tuple[float, ...]:
    try:
        vector = tuple(float(value) for value in values)
    except (TypeError, ValueError):
        return ()
    if not vector or any(not math.isfinite(value) for value in vector):
        return ()
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0:
        return ()
    return tuple(value / norm for value in vector)


def document_changes(
    previous: Sequence[KnowledgeDocument],
    current: Sequence[KnowledgeDocument],
) -> tuple[int, int, int]:
    previous_by_uri = {
        document.uri: document for document in previous
    }
    current_by_uri = {
        document.uri: document for document in current
    }
    added = sum(
        1 for uri in current_by_uri
        if uri not in previous_by_uri
    )
    removed = sum(
        1 for uri in previous_by_uri
        if uri not in current_by_uri
    )
    updated = sum(
        1 for uri, document in current_by_uri.items()
        if (
            (old := previous_by_uri.get(uri)) is not None
            and old.digest != document.digest
        )
    )
    return added, updated, removed


def knowledge_derived_view(
    state: KnowledgeIndexState,
    *,
    view_id: str,
) -> DerivedViewWatermark:
    status = {
        KnowledgeIndexStatus.EMPTY: DerivedViewStatus.EMPTY,
        KnowledgeIndexStatus.READY: DerivedViewStatus.READY,
        KnowledgeIndexStatus.DEGRADED: DerivedViewStatus.DEGRADED,
    }[KnowledgeIndexStatus(state.status)]
    return DerivedViewWatermark(
        view_id=view_id,
        kind=DerivedViewKind.KNOWLEDGE_INDEX,
        status=status,
        generation=state.generation,
        previous_generation=state.previous_generation,
        source_watermark=state.source_watermark,
        builder_version=(
            f"{state.parser_version}/{state.chunker_version}"),
        embedding_model_version=state.embedding_model_version,
        indexed_at=state.updated_at,
        items_indexed=state.chunks,
        metadata={
            "documents": state.documents,
            "embedded_chunks": state.embedded_chunks,
            "issues": list(state.issues),
        },
    )


__all__ = [
    "CHUNKER_VERSION",
    "EMBEDDING_MODEL_VERSION",
    "KnowledgeCandidate",
    "KnowledgeSnapshot",
    "PARSER_VERSION",
    "chunks_by_document",
    "deduplicate_chunks",
    "deduplicate_documents",
    "document_changes",
    "documents_by_source",
    "knowledge_derived_view",
    "normalized_vector",
    "source_watermark",
]
