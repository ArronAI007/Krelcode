"""Knowledge index state, statistics and service ports.

Split out of ``contracts.knowledge``; depends on ``knowledge`` for documents."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

from krelcode.contracts.knowledge import (
    KnowledgeDocument,
    KnowledgeIndexStatus,
    KnowledgeScope,
    KnowledgeSourceKind,
)
from .knowledge_query import (
    KnowledgeAccessScope,
    KnowledgeQuery,
    KnowledgeSearchResult,
)

__all__ = [
    "KnowledgeIndexState",
    "KnowledgeRetrieverPort",
    "KnowledgeSemanticIndexPort",
    "KnowledgeSemanticMatch",
    "KnowledgeServicePort",
    "KnowledgeSourcePort",
    "KnowledgeSourceStats",
    "SemanticEmbeddingPort",
]


@dataclass(frozen=True)
class KnowledgeSourceStats:
    source_id: str
    source_kind: KnowledgeSourceKind | str
    scope: KnowledgeScope | str
    documents: int
    chunks: int
    version: str = ""
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_kind", KnowledgeSourceKind(self.source_kind))
        object.__setattr__(self, "scope", KnowledgeScope(self.scope))

@dataclass(frozen=True)
class KnowledgeIndexState:
    """Observable lifecycle state for one atomically published knowledge index."""

    generation: int = 0
    previous_generation: int = 0
    status: KnowledgeIndexStatus | str = KnowledgeIndexStatus.EMPTY
    source_watermark: str = ""
    parser_version: str = ""
    chunker_version: str = ""
    embedding_model_version: str = ""
    documents: int = 0
    chunks: int = 0
    embedded_chunks: int = 0
    added_documents: int = 0
    updated_documents: int = 0
    removed_documents: int = 0
    reused_chunks: int = 0
    rebuilt_chunks: int = 0
    updated_at: float = 0.0
    issues: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self, "previous_generation",
            max(0, int(self.previous_generation)))
        object.__setattr__(self, "status", KnowledgeIndexStatus(self.status))
        for name in (
            "source_watermark",
            "parser_version",
            "chunker_version",
            "embedding_model_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "documents",
            "chunks",
            "embedded_chunks",
            "added_documents",
            "updated_documents",
            "removed_documents",
            "reused_chunks",
            "rebuilt_chunks",
        ):
            object.__setattr__(self, name, max(0, int(getattr(self, name))))
        object.__setattr__(self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "issues", tuple(dict.fromkeys(
                str(item) for item in self.issues if str(item).strip())))

    def as_dict(self) -> dict[str, object]:
        return {
            "generation": self.generation,
            "previous_generation": self.previous_generation,
            "status": KnowledgeIndexStatus(self.status).value,
            "source_watermark": self.source_watermark,
            "parser_version": self.parser_version,
            "chunker_version": self.chunker_version,
            "embedding_model_version": self.embedding_model_version,
            "documents": self.documents,
            "chunks": self.chunks,
            "embedded_chunks": self.embedded_chunks,
            "added_documents": self.added_documents,
            "updated_documents": self.updated_documents,
            "removed_documents": self.removed_documents,
            "reused_chunks": self.reused_chunks,
            "rebuilt_chunks": self.rebuilt_chunks,
            "updated_at": self.updated_at,
            "issues": list(self.issues),
        }

class KnowledgeSourcePort(Protocol):
    @property
    def source_id(self) -> str: ...

    @property
    def source_kind(self) -> KnowledgeSourceKind: ...

    @property
    def scope(self) -> KnowledgeScope: ...

    def collect(self) -> Sequence[KnowledgeDocument]: ...

class KnowledgeRetrieverPort(Protocol):
    def search(self, query: KnowledgeQuery) -> KnowledgeSearchResult: ...

class SemanticEmbeddingPort(Protocol):
    @property
    def model_version(self) -> str: ...

    def embed_texts(
        self,
        texts: Sequence[str],
    ) -> tuple[tuple[float, ...], ...]: ...

@dataclass(frozen=True)
class KnowledgeSemanticMatch:
    chunk_id: str
    score: float

class KnowledgeSemanticIndexPort(Protocol):
    """Filter-aware ANN/vector boundary.

    Implementations must apply ``access_scope`` before candidate generation,
    or select candidates from a pre-existing tenant/ACL namespace partition.
    Post-filtering an unrestricted ANN candidate set does not satisfy this
    contract.
    """

    def search(
        self,
        query_vector: Sequence[float],
        *,
        access_scope: KnowledgeAccessScope,
        limit: int = 10,
    ) -> tuple[KnowledgeSemanticMatch, ...]: ...

class KnowledgeServicePort(KnowledgeRetrieverPort, Protocol):
    @property
    def source_names(self) -> tuple[str, ...]: ...

    def refresh(self) -> tuple[str, ...]: ...

    def stats(self) -> tuple[KnowledgeSourceStats, ...]: ...

    def index_state(self) -> KnowledgeIndexState: ...
