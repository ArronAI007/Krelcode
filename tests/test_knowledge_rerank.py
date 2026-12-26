"""Deterministic Knowledge reranking tests."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.contracts.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeFreshness,
    KnowledgeScope,
)
from krelcode.contracts.knowledge_query import KnowledgeQuery
from krelcode.state.knowledge.local import LocalKnowledgeBase
from krelcode.state.knowledge.rerank import DeterministicKnowledgeReranker


def _document(
    *,
    document_id: str,
    uri: str,
    authority: str,
    scope: KnowledgeScope = KnowledgeScope.PROJECT,
) -> KnowledgeDocument:
    return KnowledgeDocument(
        document_id=document_id,
        source_id="source",
        scope=scope,
        title="Authentication token",
        uri=uri,
        content="# Authentication token\n\nRotate the credential.",
        authority_level=authority,
    )


def _chunk(document: KnowledgeDocument) -> KnowledgeChunk:
    return KnowledgeChunk(
        chunk_id=f"{document.document_id}:chunk",
        document_id=document.document_id,
        content=document.content,
        metadata={
            "parent_context": "Authentication token",
            "line_start": 1,
            "line_end": 3,
            "block_kinds": ["text"],
        },
    )


def test_reranker_prefers_authority_freshness_and_exact_path() -> None:
    reranker = DeterministicKnowledgeReranker()
    official = _document(
        document_id="official",
        uri="file:///src/auth/token.py.md",
        authority="authoritative",
    )
    draft = _document(
        document_id="draft",
        uri="file:///docs/billing.md",
        authority="draft",
        scope=KnowledgeScope.ORGANIZATION,
    )

    official_result = reranker.score(
        "src/auth/token.py authentication token",
        official,
        _chunk(official),
        freshness=KnowledgeFreshness.FRESH,
        lexical_score=0.8,
        semantic_score=0.7,
        rrf_score=0.8,
        semantic_available=True,
        instruction_risk=False,
    )
    draft_result = reranker.score(
        "src/auth/token.py authentication token",
        draft,
        _chunk(draft),
        freshness=KnowledgeFreshness.STALE,
        lexical_score=0.8,
        semantic_score=0.7,
        rrf_score=0.8,
        semantic_available=True,
        instruction_risk=False,
    )

    assert official_result.score > draft_result.score
    assert official_result.features["authority"] == 1.0
    assert official_result.features["context_match"] > 0
    assert "context" in official_result.reasons


def test_reranker_penalizes_instruction_risk() -> None:
    reranker = DeterministicKnowledgeReranker()
    document = _document(
        document_id="doc",
        uri="file:///runbook.md",
        authority="reference",
    )

    safe = reranker.score(
        "authentication token",
        document,
        _chunk(document),
        freshness=KnowledgeFreshness.FRESH,
        lexical_score=0.7,
        semantic_score=0.6,
        rrf_score=0.7,
        semantic_available=True,
        instruction_risk=False,
    )
    risky = reranker.score(
        "authentication token",
        document,
        _chunk(document),
        freshness=KnowledgeFreshness.FRESH,
        lexical_score=0.7,
        semantic_score=0.6,
        rrf_score=0.7,
        semantic_available=True,
        instruction_risk=True,
    )

    assert risky.score < safe.score
    assert risky.features["instruction_risk"] == 1.0
    assert "instruction-risk" in risky.reasons


def test_search_hit_exposes_rerank_breakdown(tmp_path: Path) -> None:
    directory = tmp_path / ".krelcode" / "knowledge"
    directory.mkdir(parents=True)
    (directory / "auth.md").write_text(
        "# Authentication token\n\nRotate the credential.",
        encoding="utf-8",
    )
    (directory / "auth.md.meta.json").write_text(
        json.dumps({
            "title": "Authentication token",
            "authority_level": "authoritative",
            "tags": ["security", "authentication"],
        }),
        encoding="utf-8",
    )
    base = LocalKnowledgeBase(tmp_path, home=tmp_path / "home")

    result = base.search(KnowledgeQuery(query="authentication token"))

    assert result.hits
    hit = result.hits[0]
    assert hit.score == hit.rerank_score
    assert hit.rerank_features["lexical_score"] == 1.0
    assert hit.rerank_features["authority"] == 1.0
    assert hit.rerank_features["context_match"] > 0
    assert "rerank:" in hit.retrieval_reason
    assert hit.to_evidence().metadata["rerank_features"] == dict(
        hit.rerank_features)
