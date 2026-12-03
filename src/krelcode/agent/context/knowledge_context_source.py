"""Identity-filtered Knowledge ContextSource."""

from __future__ import annotations

import hashlib
import time
from typing import Sequence

from krelcode.contracts.knowledge import KnowledgeScope, knowledge_chunk_display_text
from krelcode.contracts.knowledge_index import KnowledgeRetrieverPort
from krelcode.contracts.knowledge_query import KnowledgeHit, KnowledgeQuery
from ...core.evidence import (
    EvidenceRecord,
    EvidenceSource,
    evidence_metadata,
    render_knowledge_evidence_set,
)
from ...core.tokens import estimate_text_tokens
from .context_contracts import (
    CATEGORY_KNOWLEDGE,
    TRUST_UNTRUSTED,
    ContextLayer,
    ContextTokenContribution,
)
from .context_request import ContextRequest


class KnowledgeContextSource:
    """Expose access-filtered knowledge as non-instruction evidence."""

    name = "knowledge"

    def __init__(self, retriever: KnowledgeRetrieverPort) -> None:
        self.retriever = retriever

    def collect(self, request: "ContextRequest") -> Sequence[ContextLayer]:
        query_text = _knowledge_query_text(request)
        if not query_text:
            return ()
        started = time.perf_counter()
        result = self.retriever.search(KnowledgeQuery(
            query=query_text,
            limit=4,
            principal=request.principal.principal_id,
            tenant_id=request.principal.tenant_id,
            organization_id=request.principal.organization_id,
            project_id=request.project_id,
            session_id=request.session_id,
            task_id=request.task_id,
            max_tokens=1_400,
            include_expired=False,
        ))
        retrieval_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        if not result.hits:
            return ()
        records = tuple(
            _knowledge_evidence_record(hit) for hit in result.hits)
        metadata = evidence_metadata(
            records,
            origin="knowledge_index",
            extra={
                "knowledge_hit_ids": tuple(
                    hit.chunk.chunk_id for hit in result.hits),
                "knowledge_document_ids": tuple(
                    hit.document.document_id for hit in result.hits),
                "knowledge_sources": tuple(sorted({
                    hit.document.source_id for hit in result.hits})),
                "knowledge_tokens": estimate_text_tokens(
                    "\n".join(record.content for record in records)),
                "knowledge_query_digest": hashlib.sha256(
                    query_text.encode("utf-8")).hexdigest(),
                "knowledge_query_chars": len(query_text),
                "knowledge_retrieval_ms": retrieval_ms,
                "knowledge_retrieval_status": "ok",
                "knowledge_hits": tuple({
                    "id": hit.chunk.chunk_id,
                    "document_id": hit.document.document_id,
                    "source": hit.document.source_id,
                    "scope": KnowledgeScope(hit.document.scope).value,
                    "version": hit.document.version.version,
                    "owner": hit.document.owner,
                    "authority_level": hit.document.authority_level,
                    "effective_from": hit.document.effective_from,
                    "conflict_group": hit.document.conflict_group,
                    "freshness": hit.freshness.value,
                    "score": hit.score,
                    "rerank_score": hit.rerank_score,
                    "rerank_features": dict(hit.rerank_features),
                    "rerank_reasons": list(hit.rerank_reasons),
                    "code_entities": [
                        item.to_dict() for item in hit.chunk.anchors
                    ],
                    "freshness_envelope": dict(hit.freshness_envelope),
                    "retrieval_reason": hit.retrieval_reason,
                    "matched_terms": list(hit.matched_terms),
                    "instruction_risk": hit.instruction_risk,
                    "query_trace": hit.query_trace,
                    "citation": hit.to_evidence().citation,
                    "tokens": estimate_text_tokens(hit.chunk.content),
                } for hit in result.hits),
                "knowledge_issues": result.issues,
                "knowledge_read_decision": (
                    result.read_decision.to_dict()
                    if result.read_decision is not None else {}
                ),
            },
        )
        content = render_knowledge_evidence_set(
            records, origin="knowledge_index")
        return (ContextLayer(
            id="knowledge:retrieved",
            source=self.name,
            category=CATEGORY_KNOWLEDGE,
            content=content,
            trust=TRUST_UNTRUSTED,
            origin="knowledge_index",
            source_type="knowledge",
            source_id="knowledge:retrieved",
            scope="mixed",
            version=",".join(sorted({
                hit.document.version.version
                for hit in result.hits
                if hit.document.version.version
            })),
            permission_basis="knowledge_access_policy+asset_scope",
            selected_reason="goal lexical retrieval",
            transform="retrieved_evidence",
            priority=70,
            cacheable=False,
            compactable=True,
            metadata=metadata,
            token_contributions=(ContextTokenContribution(
                "knowledge:retrieved",
                CATEGORY_KNOWLEDGE,
                estimate_text_tokens(content),
            ),),
        ),)


def _knowledge_query_text(request: "ContextRequest") -> str:
    if request.application_request is not None:
        goal = str(request.application_request.goal or "").strip()
        if goal:
            return goal
    for message in reversed(request.history):
        if message.role == "user":
            return str(message.content or "").strip()
    return ""


def _knowledge_evidence_record(hit: KnowledgeHit) -> EvidenceRecord:
    document = hit.document
    evidence = hit.to_evidence()
    return EvidenceRecord(
        id=hit.chunk.chunk_id,
        source=EvidenceSource.KNOWLEDGE,
        content=knowledge_chunk_display_text(hit.chunk),
        scope=KnowledgeScope(document.scope).value,
        kind="knowledge",
        trust="untrusted",
        confidence=(
            min(0.75, 0.25 + hit.score / 20.0)
            if hit.instruction_risk
            else min(0.95, 0.3 + hit.score / 20.0)
        ),
        requires_validation=True,
        origin=document.source_id,
        metadata={
            "document_id": document.document_id,
            "title": document.title,
            "uri": document.uri,
            "version": document.version.version,
            "digest": document.digest,
            "owner": document.owner,
            "authority_level": document.authority_level,
            "effective_from": document.effective_from,
            "supersedes": document.supersedes,
            "conflict_group": document.conflict_group,
            "freshness": hit.freshness.value,
            "source_kind": document.metadata.get("source_kind", ""),
            "tags": list(document.tags),
            "retrieval_reason": hit.retrieval_reason,
            "matched_terms": list(hit.matched_terms),
            "permission_scope": hit.access_reason,
            "citation": evidence.citation,
            "query_trace": hit.query_trace,
            "instruction_risk": hit.instruction_risk,
        },
    )


__all__ = ["KnowledgeContextSource"]
