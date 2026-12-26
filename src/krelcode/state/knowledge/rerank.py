"""Deterministic, explainable reranking for Knowledge candidates."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

from krelcode.contracts.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeFreshness,
    KnowledgeScope,
)

_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)


@dataclass(frozen=True)
class RerankSignals:
    lexical_score: float = 0.0
    semantic_score: float = 0.0
    rrf_score: float = 0.0
    authority: float = 0.5
    freshness: float = 0.5
    context_match: float = 0.0
    tag_match: float = 0.0
    scope_priority: float = 0.5
    code_match: float = 0.0
    instruction_risk: float = 0.0
    semantic_available: bool = False


@dataclass(frozen=True)
class RerankResult:
    score: float
    features: Mapping[str, float]
    reasons: tuple[str, ...]


class DeterministicKnowledgeReranker:
    """Blend comparable retrieval features without invoking another model."""

    def score(
        self,
        query: str,
        document: KnowledgeDocument,
        chunk: KnowledgeChunk,
        *,
        freshness: KnowledgeFreshness,
        lexical_score: float,
        semantic_score: float,
        rrf_score: float,
        semantic_available: bool,
        instruction_risk: bool,
    ) -> RerankResult:
        query_terms = set(_tokens(query))
        context_terms = set(_tokens(" ".join((
            document.title,
            str(chunk.metadata.get("parent_context") or ""),
            document.uri,
        ))))
        title_path = str(chunk.metadata.get("parent_context") or "")
        tag_terms = {
            token for tag in document.tags for token in _tokens(tag)
        }
        block_kinds = chunk.metadata.get("block_kinds")
        code_match = (
            1.0 if (
                isinstance(block_kinds, (list, tuple))
                and "code" in block_kinds
                and _mentions_code(query)
            ) else 0.0
        )
        signals = RerankSignals(
            lexical_score=_unit(lexical_score),
            semantic_score=_unit(semantic_score),
            rrf_score=_unit(rrf_score),
            authority=_authority(document.authority_level),
            freshness=_freshness(freshness),
            context_match=(
                len(query_terms & context_terms) / max(1, len(query_terms))
                + (0.15 if query.casefold() in title_path.casefold()
                   and query.strip() else 0.0)
            ),
            tag_match=(
                len(query_terms & tag_terms) / max(1, len(query_terms))),
            scope_priority=_scope_priority(document.scope),
            code_match=code_match,
            instruction_risk=1.0 if instruction_risk else 0.0,
            semantic_available=semantic_available,
        )
        weights = _weights(semantic_available)
        score = (
            weights["lexical"] * signals.lexical_score
            + weights["semantic"] * signals.semantic_score
            + weights["rrf"] * signals.rrf_score
            + weights["authority"] * signals.authority
            + weights["freshness"] * signals.freshness
            + weights["context"] * min(1.0, signals.context_match)
            + weights["tag"] * signals.tag_match
            + weights["scope"] * signals.scope_priority
            + weights["code"] * signals.code_match
            - 0.08 * signals.instruction_risk
        )
        return RerankResult(
            score=max(0.0, min(1.0, score)),
            features={
                "lexical_score": signals.lexical_score,
                "semantic_score": signals.semantic_score,
                "rrf_score": signals.rrf_score,
                "authority": signals.authority,
                "freshness": signals.freshness,
                "context_match": min(1.0, signals.context_match),
                "tag_match": signals.tag_match,
                "scope_priority": signals.scope_priority,
                "code_match": signals.code_match,
                "instruction_risk": signals.instruction_risk,
            },
            reasons=(
                "semantic" if signals.semantic_score > 0 else "",
                "lexical" if signals.lexical_score > 0 else "",
                "context" if signals.context_match > 0 else "",
                "code" if signals.code_match > 0 else "",
                "tag" if signals.tag_match > 0 else "",
                "authority" if signals.authority >= 0.8 else "",
                "fresh" if signals.freshness >= 1.0 else "",
                "instruction-risk" if signals.instruction_risk > 0 else "",
            ),
        )


def _weights(semantic_available: bool) -> dict[str, float]:
    if semantic_available:
        return {
            "lexical": 0.18,
            "semantic": 0.24,
            "rrf": 0.18,
            "authority": 0.13,
            "freshness": 0.08,
            "context": 0.09,
            "tag": 0.04,
            "scope": 0.03,
            "code": 0.03,
        }
    return {
        "lexical": 0.31,
        "semantic": 0.0,
        "rrf": 0.24,
        "authority": 0.14,
        "freshness": 0.09,
        "context": 0.10,
        "tag": 0.05,
        "scope": 0.04,
        "code": 0.03,
    }


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(
        token.casefold()
        for token in _TOKEN_RE.findall(str(text or ""))
        if len(token) > 1
    )


def _mentions_code(query: str) -> bool:
    value = str(query or "")
    return any(marker in value for marker in (
        "::", "()", "=>", "->", "/", "_", ".py", ".js", ".ts",
    ))


def _authority(value: str) -> float:
    return {
        "authoritative": 1.0,
        "official": 0.9,
        "approved": 0.85,
        "reference": 0.6,
        "community": 0.35,
        "draft": 0.2,
    }.get(str(value or "").strip().lower(), 0.5)


def _freshness(value: KnowledgeFreshness | str) -> float:
    return {
        KnowledgeFreshness.FRESH: 1.0,
        KnowledgeFreshness.UNKNOWN: 0.55,
        KnowledgeFreshness.STALE: 0.35,
        KnowledgeFreshness.EXPIRED: 0.0,
    }[KnowledgeFreshness(value)]


def _scope_priority(value: KnowledgeScope | str) -> float:
    return {
        KnowledgeScope.SESSION: 1.0,
        KnowledgeScope.PROJECT: 0.9,
        KnowledgeScope.USER: 0.75,
        KnowledgeScope.ORGANIZATION: 0.65,
    }[KnowledgeScope(value)]


def _unit(value: float) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "DeterministicKnowledgeReranker",
    "RerankResult",
    "RerankSignals",
]
