"""Knowledge queries, hits and search results.

Split out of ``contracts.knowledge``; depends on ``knowledge`` for documents."""

from __future__ import annotations

from .derived_view import DerivedReadDecision, ReadConsistencyMode
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional

from krelcode.contracts.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeFreshness,
    KnowledgeScope,
    knowledge_chunk_display_text,
)

from krelcode.contracts.knowledge import _metadata_strings

__all__ = [
    "KnowledgeAccessScope",
    "KnowledgeEvidence",
    "KnowledgeHit",
    "KnowledgeQuery",
    "KnowledgeSearchResult",
]


@dataclass(frozen=True)
class KnowledgeQuery:
    query: str
    limit: int = 8
    scopes: tuple[KnowledgeScope, ...] = ()
    principal: str = "local"
    tenant_id: str = ""
    organization_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    agent_id: str = ""
    execution_id: str = ""
    session_id: str = ""
    task_id: str = ""
    tags: tuple[str, ...] = ()
    max_tokens: int = 4000
    include_expired: bool = False
    read_consistency: ReadConsistencyMode | str = ReadConsistencyMode.DERIVED_OK
    required_generation: int = 0
    maximum_index_age_ms: int = 0

    def __post_init__(self) -> None:
        query = " ".join(str(self.query or "").split())
        if not query:
            raise ValueError("knowledge query 不能为空")
        object.__setattr__(self, "query", query)
        object.__setattr__(self, "limit", max(1, min(int(self.limit), 50)))
        object.__setattr__(
            self,
            "scopes",
            tuple(KnowledgeScope(item) for item in self.scopes),
        )
        object.__setattr__(
            self, "tags", tuple(dict.fromkeys(str(item) for item in self.tags if str(item))))
        object.__setattr__(self, "principal", str(self.principal or "local"))
        for name in (
            "tenant_id", "organization_id", "project_id",
            "workspace_id", "agent_id", "execution_id",
            "session_id", "task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "max_tokens", max(1, int(self.max_tokens)))
        object.__setattr__(
            self,
            "read_consistency",
            ReadConsistencyMode(self.read_consistency),
        )
        object.__setattr__(
            self,
            "required_generation",
            max(0, int(self.required_generation)),
        )
        object.__setattr__(
            self,
            "maximum_index_age_ms",
            max(0, int(self.maximum_index_age_ms)),
        )

@dataclass(frozen=True)
class KnowledgeAccessScope:
    """Caller identity that must be applied before semantic scoring."""

    principal_id: str = "local"
    tenant_id: str = ""
    organization_id: str = ""
    project_id: str = ""
    session_id: str = ""
    task_id: str = ""

    def __post_init__(self) -> None:
        for name in (
            "principal_id", "tenant_id", "organization_id",
            "project_id", "session_id", "task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.principal_id:
            raise ValueError("KnowledgeAccessScope.principal_id 不能为空")

    @classmethod
    def from_query(cls, query: "KnowledgeQuery") -> "KnowledgeAccessScope":
        return cls(
            principal_id=query.principal,
            tenant_id=query.tenant_id,
            organization_id=query.organization_id,
            project_id=query.project_id,
            session_id=query.session_id,
            task_id=query.task_id,
        )

    def allows_document(self, document: "KnowledgeDocument") -> bool:
        allowed, _reason = document.access.allows(
            self.principal_id, document.tags)
        if not allowed:
            return False
        asset = document.asset
        if asset is None:
            return True
        allowed, _reason = asset.allows_identity(
            principal_id=self.principal_id,
            tenant_id=self.tenant_id,
            organization_id=self.organization_id,
            project_id=self.project_id,
            session_id=self.session_id,
            task_id=self.task_id,
            require_scope_context=any((
                self.principal_id, self.tenant_id,
                self.organization_id, self.project_id,
                self.session_id, self.task_id,
            )),
        )
        return allowed

@dataclass(frozen=True)
class KnowledgeHit:
    document: KnowledgeDocument
    chunk: KnowledgeChunk
    score: float
    freshness: KnowledgeFreshness
    access_reason: str = ""
    retrieval_reason: str = ""
    matched_terms: tuple[str, ...] = ()
    instruction_risk: bool = False
    query_trace: str = ""
    rerank_score: float = 0.0
    rerank_features: Mapping[str, float] = field(default_factory=dict)
    rerank_reasons: tuple[str, ...] = ()
    freshness_envelope: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "rerank_score", max(0.0, float(self.rerank_score)))
        object.__setattr__(
            self,
            "rerank_features",
            MappingProxyType({
                str(key): float(value)
                for key, value in self.rerank_features.items()
            }),
        )
        object.__setattr__(
            self,
            "rerank_reasons",
            tuple(item for item in self.rerank_reasons if item),
        )
        object.__setattr__(
            self,
            "freshness_envelope",
            MappingProxyType(dict(self.freshness_envelope)),
        )

    def to_evidence(self) -> "KnowledgeEvidence":
        document = self.document
        asset = document.asset
        return KnowledgeEvidence(
            evidence_id=self.chunk.chunk_id,
            content=knowledge_chunk_display_text(self.chunk),
            source_id=document.source_id,
            document_id=document.document_id,
            version=document.version.version,
            effective_from=document.effective_from,
            owner=document.owner,
            authority_level=document.authority_level,
            scope=KnowledgeScope(document.scope),
            tenant_id=str(asset.tenant_id if asset is not None else ""),
            project_id=str(asset.project_id if asset is not None else ""),
            permission_scope=self.access_reason or "asset-scope",
            retrieval_reason=self.retrieval_reason or "lexical-relevance",
            score=self.score,
            freshness=self.freshness,
            expires_at=document.expires_at,
            citation=(
                f"{document.uri}#{self.chunk.chunk_id}"
                if document.uri else self.chunk.chunk_id
            ),
            query_trace=self.query_trace,
            instruction_risk=self.instruction_risk,
            metadata={
                "matched_terms": list(self.matched_terms),
                "source_kind": document.metadata.get("source_kind", ""),
                "tags": list(document.tags),
                "title_path": _metadata_strings(
                    self.chunk.metadata.get("title_path")),
                "parent_context": self.chunk.metadata.get(
                    "parent_context", ""),
                "line_start": self.chunk.metadata.get("line_start", 0),
                "line_end": self.chunk.metadata.get("line_end", 0),
                "block_kinds": _metadata_strings(
                    self.chunk.metadata.get("block_kinds")),
                "code_languages": _metadata_strings(
                    self.chunk.metadata.get("code_languages")),
                "has_table": bool(self.chunk.metadata.get("has_table", False)),
                "parent_chunk_id": self.chunk.metadata.get(
                    "parent_chunk_id", ""),
                "rerank_score": self.rerank_score,
                "rerank_features": dict(self.rerank_features),
                "rerank_reasons": list(self.rerank_reasons),
                "freshness_envelope": dict(self.freshness_envelope),
                "code_entities": [
                    item.to_dict() for item in self.chunk.anchors
                ],
            },
        )

@dataclass(frozen=True)
class KnowledgeEvidence:
    """Structured, citation-ready fact returned by knowledge retrieval."""

    evidence_id: str
    content: str
    source_id: str
    document_id: str
    version: str = ""
    effective_from: float = 0.0
    owner: str = ""
    authority_level: str = "reference"
    scope: KnowledgeScope | str = KnowledgeScope.PROJECT
    tenant_id: str = ""
    project_id: str = ""
    permission_scope: str = ""
    retrieval_reason: str = ""
    score: float = 0.0
    freshness: KnowledgeFreshness | str = KnowledgeFreshness.UNKNOWN
    expires_at: Optional[float] = None
    citation: str = ""
    query_trace: str = ""
    instruction_risk: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "evidence_id", "source_id", "document_id", "version", "owner",
            "authority_level", "tenant_id", "project_id", "permission_scope",
            "retrieval_reason", "citation", "query_trace",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.evidence_id:
            raise ValueError("knowledge evidence_id 不能为空")
        if not self.content.strip():
            raise ValueError("knowledge evidence content 不能为空")
        object.__setattr__(self, "scope", KnowledgeScope(self.scope))
        object.__setattr__(
            self, "freshness", KnowledgeFreshness(self.freshness))
        object.__setattr__(
            self, "authority_level",
            str(self.authority_level or "reference").lower())
        object.__setattr__(self, "score", max(0.0, float(self.score)))
        object.__setattr__(
            self,
            "effective_from",
            max(0.0, float(self.effective_from or 0.0)),
        )
        object.__setattr__(
            self,
            "expires_at",
            float(self.expires_at) if self.expires_at is not None else None,
        )
        object.__setattr__(
            self, "instruction_risk", bool(self.instruction_risk))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_dict(self) -> dict[str, object]:
        return {
            "evidence_id": self.evidence_id,
            "content": self.content,
            "source_id": self.source_id,
            "document_id": self.document_id,
            "version": self.version,
            "effective_from": self.effective_from,
            "owner": self.owner,
            "authority_level": self.authority_level,
            "scope": KnowledgeScope(self.scope).value,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "permission_scope": self.permission_scope,
            "retrieval_reason": self.retrieval_reason,
            "score": self.score,
            "freshness": KnowledgeFreshness(self.freshness).value,
            "expires_at": self.expires_at,
            "citation": self.citation,
            "query_trace": self.query_trace,
            "instruction_risk": self.instruction_risk,
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class KnowledgeSearchResult:
    query: KnowledgeQuery
    hits: tuple[KnowledgeHit, ...] = ()
    issues: tuple[str, ...] = ()
    source_count: int = 0
    read_decision: DerivedReadDecision | None = None

    @property
    def evidence(self) -> tuple[KnowledgeEvidence, ...]:
        return tuple(hit.to_evidence() for hit in self.hits)
