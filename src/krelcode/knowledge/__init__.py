"""Versioned organization knowledge sources, indexing and retrieval."""

from krelcode.contracts.knowledge import KnowledgeIndexStatus
from krelcode.contracts.knowledge_index import KnowledgeIndexState
from krelcode.contracts.knowledge_query import KnowledgeEvidence
from .local import LocalKnowledgeBase, LocalKnowledgeSource
from .adapters import (
    LocalDeterministicVectorIndex,
    LocalHybridSearchAdapter,
    reciprocal_rank_fusion,
)
from .ab_eval import (
    KnowledgeABComparisonReport,
    KnowledgeABObservation,
    KnowledgeABTaskCase,
    coding_agent_knowledge_ab_suite,
    evaluate_knowledge_ab,
)
from .chunking import chunk_document, chunk_search_text
from .embeddings import (
    EmbeddingError,
    OpenAICompatibleEmbeddingModel,
    openai_embedding_from_config,
)
from .rerank import DeterministicKnowledgeReranker
from .tools import KnowledgeSearchTool

__all__ = [
    "KnowledgeSearchTool",
    "KnowledgeEvidence",
    "KnowledgeIndexState",
    "KnowledgeIndexStatus",
    "LocalKnowledgeBase",
    "LocalKnowledgeSource",
    "LocalDeterministicVectorIndex",
    "LocalHybridSearchAdapter",
    "reciprocal_rank_fusion",
    "chunk_document",
    "chunk_search_text",
    "EmbeddingError",
    "OpenAICompatibleEmbeddingModel",
    "openai_embedding_from_config",
    "DeterministicKnowledgeReranker",
    "KnowledgeABComparisonReport",
    "KnowledgeABObservation",
    "KnowledgeABTaskCase",
    "coding_agent_knowledge_ab_suite",
    "evaluate_knowledge_ab",
]
