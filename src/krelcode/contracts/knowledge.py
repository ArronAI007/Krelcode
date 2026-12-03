"""Knowledge-source, indexing and retrieval contracts.

Knowledge is organization content, not model-generated memory. It remains
evidence-only and must carry source, version, freshness and access metadata.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence

from .asset import AssetEnvelope, AssetRetention, AssetScope
from .derived_view import (
    DerivedReadDecision,
    ReadConsistencyMode,
)
from .ontology import CodeEntityAnchor
from .catalog import MetadataVisibility, PolicyRef
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateAccessPolicy,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
    StorageCapabilities,
)
from .architecture import ResourceKind, ResourceRef


class KnowledgeScope(str, Enum):
    USER = "user"
    PROJECT = "project"
    ORGANIZATION = "organization"
    SESSION = "session"


class KnowledgeFreshness(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


class KnowledgeSourceKind(str, Enum):
    LOCAL_DOCUMENTS = "local_documents"
    MCP = "mcp"
    WEB = "web"
    CUSTOM = "custom"


class KnowledgeIndexStatus(str, Enum):
    EMPTY = "empty"
    READY = "ready"
    DEGRADED = "degraded"


@dataclass(frozen=True)
class KnowledgeVersion:
    version: str = ""
    digest: str = ""
    created_at: float = 0.0


@dataclass(frozen=True)
class KnowledgeAccessPolicy:
    """Pre-retrieval access constraints for one knowledge document."""

    allowed_principals: tuple[str, ...] = ()
    denied_tags: tuple[str, ...] = ()
    policy_version: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "allowed_principals",
            tuple(str(item).strip() for item in self.allowed_principals if str(item).strip()),
        )
        object.__setattr__(
            self,
            "denied_tags",
            tuple(str(item).strip() for item in self.denied_tags if str(item).strip()),
        )

    def allows(self, principal: str, tags: Sequence[str]) -> tuple[bool, str]:
        normalized_principal = str(principal or "local").strip()
        if self.allowed_principals and normalized_principal not in self.allowed_principals:
            return False, "principal-not-allowed"
        denied = set(self.denied_tags).intersection(str(tag) for tag in tags)
        if denied:
            return False, "tag-denied:" + ",".join(sorted(denied))
        return True, ""


@dataclass(frozen=True)
class KnowledgeDocument:
    document_id: str
    source_id: str
    scope: KnowledgeScope | str
    title: str
    uri: str
    content: str
    media_type: str = "text/markdown"
    version: KnowledgeVersion = field(default_factory=KnowledgeVersion)
    updated_at: float = 0.0
    expires_at: Optional[float] = None
    tags: tuple[str, ...] = ()
    access: KnowledgeAccessPolicy = field(default_factory=KnowledgeAccessPolicy)
    owner: str = ""
    authority_level: str = "reference"
    effective_from: float = 0.0
    supersedes: str = ""
    conflict_group: str = ""
    asset: Optional[AssetEnvelope] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope", KnowledgeScope(self.scope))
        object.__setattr__(self, "document_id", str(self.document_id or "").strip())
        object.__setattr__(self, "source_id", str(self.source_id or "").strip())
        object.__setattr__(self, "title", str(self.title or "").strip())
        object.__setattr__(self, "uri", str(self.uri or "").strip())
        content = str(self.content or "")
        object.__setattr__(self, "content", content)
        object.__setattr__(
            self, "tags", tuple(dict.fromkeys(str(item) for item in self.tags if str(item))))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(self, "owner", str(self.owner or "").strip())
        object.__setattr__(
            self,
            "authority_level",
            str(self.authority_level or "reference").strip().lower(),
        )
        object.__setattr__(
            self, "effective_from", max(0.0, float(self.effective_from)))
        object.__setattr__(
            self, "supersedes", str(self.supersedes or "").strip())
        object.__setattr__(
            self, "conflict_group", str(self.conflict_group or "").strip())
        if not self.document_id:
            raise ValueError("knowledge document_id 不能为空")
        if not self.source_id:
            raise ValueError("knowledge source_id 不能为空")
        if not self.uri:
            raise ValueError("knowledge uri 不能为空")
        if not self.content.strip():
            raise ValueError("knowledge content 不能为空")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        version = self.version
        if not version.digest:
            version = KnowledgeVersion(
                version=version.version,
                digest=digest,
                created_at=version.created_at,
            )
        object.__setattr__(self, "version", version)
        if self.asset is None:
            scope = KnowledgeScope(self.scope)
            raw_derived = self.metadata.get("derived_from")
            derived_from = (
                tuple(str(item) for item in raw_derived)
                if isinstance(raw_derived, (list, tuple)) else ()
            )
            object.__setattr__(self, "asset", AssetEnvelope(
                asset_id=self.document_id,
                asset_type="knowledge",
                scope={
                    KnowledgeScope.USER: AssetScope.USER,
                    KnowledgeScope.PROJECT: AssetScope.PROJECT,
                    KnowledgeScope.ORGANIZATION: AssetScope.ORGANIZATION,
                    KnowledgeScope.SESSION: AssetScope.SESSION,
                }[scope],
                owner=self.owner,
                tenant_id=str(self.metadata.get("tenant_id") or ""),
                organization_id=str(
                    self.metadata.get("organization_id") or ""),
                project_id=str(self.metadata.get("project_id") or ""),
                user_id=str(self.metadata.get("user_id") or ""),
                session_id=str(self.metadata.get("session_id") or ""),
                version=version.version or self.digest[:12],
                created_at=version.created_at,
                updated_at=self.updated_at,
                last_verified_at=self.updated_at or None,
                content_digest=self.digest,
                policy_version=self.access.policy_version,
                retention=str(
                    self.metadata.get("retention")
                    or AssetRetention.PROJECT.value),
                expires_at=self.expires_at,
                derived_from=derived_from,
                metadata={"knowledge_scope": scope.value},
            ))

    @property
    def digest(self) -> str:
        return self.version.digest

    def freshness(self, *, now: Optional[float] = None) -> KnowledgeFreshness:
        current = time.time() if now is None else float(now)
        if self.expires_at is None:
            return KnowledgeFreshness.FRESH
        if self.expires_at <= current:
            return KnowledgeFreshness.EXPIRED
        if self.updated_at and current - self.updated_at > max(
                self.expires_at - self.updated_at, 1.0) * 0.8:
            return KnowledgeFreshness.STALE
        return KnowledgeFreshness.FRESH


@dataclass(frozen=True)
class KnowledgeChunk:
    chunk_id: str
    document_id: str
    content: str
    ordinal: int = 0
    digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)
    anchors: tuple[CodeEntityAnchor, ...] = ()

    def __post_init__(self) -> None:
        content = str(self.content or "")
        object.__setattr__(self, "chunk_id", str(self.chunk_id or "").strip())
        object.__setattr__(self, "document_id", str(self.document_id or "").strip())
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self,
            "anchors",
            tuple(
                item if isinstance(item, CodeEntityAnchor)
                else CodeEntityAnchor(
                    entity_id=str(getattr(item, "entity_id", "")),
                    entity_type=str(getattr(item, "entity_type", "")),
                    source=str(getattr(item, "source", "")),
                    line=int(getattr(item, "line", 0) or 0),
                    confidence=float(getattr(item, "confidence", 1.0)),
                    basis=str(getattr(item, "basis", "declared")),
                )
                for item in self.anchors
            ),
        )
        if not self.chunk_id or not self.document_id:
            raise ValueError("knowledge chunk_id/document_id 不能为空")
        if not content.strip():
            raise ValueError("knowledge chunk content 不能为空")
        if not self.digest:
            object.__setattr__(
                self,
                "digest",
                hashlib.sha256(content.encode("utf-8")).hexdigest(),
            )


def knowledge_chunk_display_text(chunk: KnowledgeChunk) -> str:
    """Add bounded source context without changing the stored source fragment."""
    parent_context = str(chunk.metadata.get("parent_context") or "").strip()
    line_start = _metadata_int(chunk.metadata.get("line_start"))
    line_end = _metadata_int(chunk.metadata.get("line_end"))
    anchors: list[str] = []
    if parent_context:
        anchors.append(f"section: {parent_context}")
    if line_start:
        anchors.append(
            f"lines: {line_start}-{line_end or line_start}")
    if not anchors:
        return chunk.content
    return f"[Source context | {'; '.join(anchors)}]\n{chunk.content}"


def _metadata_int(value: object) -> int:
    try:
        return max(0, int(str(value or "0")))
    except (TypeError, ValueError):
        return 0


def _metadata_strings(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value]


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


def knowledge_document_state_object(
    document: KnowledgeDocument,
) -> StateObjectManifest:
    asset = document.asset
    return StateObjectManifest(
        object_id=document.document_id,
        object_kind=StateObjectKind.KNOWLEDGE_DOCUMENT,
        scope=_knowledge_state_scope(document.scope),
        tenant_id=str(asset.tenant_id if asset is not None else ""),
        principal_id=str(asset.user_id if asset is not None else ""),
        project_id=str(asset.project_id if asset is not None else ""),
        workspace_id=str(asset.project_id if asset is not None else ""),
        session_id=str(asset.session_id if asset is not None else ""),
        owner=document.owner,
        source=document.uri,
        source_system="knowledge-runtime",
        version=document.version.version,
        digest=document.digest,
        size_bytes=len(document.content.encode("utf-8")),
        rebuildable=False,
        rebuild_cost_class=RebuildCostClass.NONE,
        retention_rule_id=(
            "knowledge-document:"
            f"{asset.retention if asset is not None else document.metadata.get('retention', 'project')}"
        ),
        status=StateObjectStatus.ACTIVE,
        retention=str(
            asset.retention if asset is not None else document.metadata.get(
                "retention", "")),
        consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
        physical_backend="knowledge_store",
        access_policy=StateAccessPolicy(
            allowed_principal_ids=document.access.allowed_principals,
            sensitivity=str(
                document.metadata.get("sensitivity") or "internal"),
        ),
        policy_ref=PolicyRef(
            policy_id="knowledge-document-default",
            version=document.access.policy_version or "1",
            sensitivity=str(
                document.metadata.get("sensitivity") or "internal"),
            visibility=(
                MetadataVisibility.PROJECT
                if KnowledgeScope(document.scope) is not KnowledgeScope.USER
                else MetadataVisibility.PRIVATE
            ),
            retention=(
                asset.retention if asset is not None else "project"),
        ),
        resource_ref=ResourceRef(
            ref_id="",
            kind=ResourceKind.KNOWLEDGE,
            stable_id=document.document_id,
            version=document.version.version,
            digest=document.digest,
            uri=document.uri,
            tenant_id=str(asset.tenant_id if asset is not None else ""),
            owner_principal_id=str(
                asset.user_id if asset is not None else ""),
            storage_backend="knowledge_store",
            content_type=document.media_type,
        ),
        metadata={"source_id": document.source_id},
    )


def knowledge_chunk_state_object(
    chunk: KnowledgeChunk,
    document: KnowledgeDocument,
) -> StateObjectManifest:
    document_manifest = knowledge_document_state_object(document)
    return StateObjectManifest(
        object_id=chunk.chunk_id,
        object_kind=StateObjectKind.KNOWLEDGE_CHUNK,
        scope=document_manifest.scope,
        tenant_id=document_manifest.tenant_id,
        principal_id=document_manifest.principal_id,
        project_id=document_manifest.project_id,
        workspace_id=document_manifest.workspace_id,
        session_id=document_manifest.session_id,
        owner=document_manifest.owner,
        source=document.uri,
        source_system="knowledge-runtime",
        version=str(chunk.ordinal),
        digest=chunk.digest,
        size_bytes=len(chunk.content.encode("utf-8")),
        rebuildable=True,
        rebuild_cost_class=RebuildCostClass.CHEAP,
        retention_rule_id=(
            f"knowledge-chunk:{document.access.policy_version or '1'}"
        ),
        status=StateObjectStatus.ACTIVE,
        retention=document_manifest.retention,
        consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
        physical_backend="knowledge_index",
        access_policy=document_manifest.access_policy,
        policy_ref=document_manifest.policy_ref,
        resource_ref=ResourceRef(
            ref_id="",
            kind=ResourceKind.KNOWLEDGE,
            stable_id=chunk.chunk_id,
            version=str(chunk.ordinal),
            digest=chunk.digest,
            uri=f"knowledge:{document.document_id}#chunk-{chunk.ordinal}",
            storage_backend="knowledge_index",
        ),
        derived_from=(document.document_id,),
        metadata={
            **dict(chunk.metadata),
            "code_entities": [
                item.to_dict() for item in chunk.anchors
            ],
        },
    )


def knowledge_storage_capabilities() -> StorageCapabilities:
    return StorageCapabilities(
        backend="knowledge_store",
        append_only=False,
        object_versioning=True,
        full_text_search=True,
        vector_search=False,
        graph_relations=False,
        snapshot=True,
        atomic_delete=True,
        consistency_model="eventual_search",
    )


def knowledge_index_storage_capabilities() -> StorageCapabilities:
    return StorageCapabilities(
        backend="knowledge_index",
        append_only=False,
        object_versioning=True,
        full_text_search=True,
        vector_search=True,
        graph_relations=False,
        snapshot=True,
        atomic_delete=True,
        consistency_model="eventual_search",
    )


def _knowledge_state_scope(scope: KnowledgeScope | str) -> StateScope:
    return {
        KnowledgeScope.SESSION: StateScope.SESSION,
        KnowledgeScope.USER: StateScope.USER,
        KnowledgeScope.PROJECT: StateScope.PROJECT,
        KnowledgeScope.ORGANIZATION: StateScope.ORGANIZATION,
    }.get(KnowledgeScope(scope), StateScope.TENANT)


__all__ = [
    "KnowledgeAccessPolicy",
    "KnowledgeAccessScope",
    "KnowledgeChunk",
    "KnowledgeDocument",
    "KnowledgeEvidence",
    "KnowledgeIndexState",
    "KnowledgeIndexStatus",
    "KnowledgeFreshness",
    "KnowledgeHit",
    "KnowledgeQuery",
    "KnowledgeRetrieverPort",
    "KnowledgeScope",
    "KnowledgeSearchResult",
    "KnowledgeSemanticIndexPort",
    "KnowledgeSemanticMatch",
    "SemanticEmbeddingPort",
    "KnowledgeServicePort",
    "KnowledgeSourceKind",
    "KnowledgeSourcePort",
    "KnowledgeSourceStats",
    "KnowledgeVersion",
    "knowledge_chunk_state_object",
    "knowledge_chunk_display_text",
    "knowledge_document_state_object",
    "knowledge_index_storage_capabilities",
    "knowledge_storage_capabilities",
]
