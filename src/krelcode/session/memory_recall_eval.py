"""Deterministic recall evaluation for long-term memory."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from .memory_models import (
    MemoryOrigin,
    MemoryScope,
    MemoryStabilityLayer,
    MemoryType,
)


@dataclass(frozen=True)
class MemoryRecallCase:
    case_id: str
    query: str
    expected_ids: tuple[str, ...]
    forbidden_ids: tuple[str, ...] = ()
    stale_ids: tuple[str, ...] = ()
    scopes: tuple[MemoryScope | str, ...] = ()
    origins: tuple[MemoryOrigin | str, ...] = ()
    stability_layers: tuple[MemoryStabilityLayer | str, ...] = ()
    memory_types: tuple[MemoryType | str, ...] = ()
    limit: int = 8

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "case_id", str(self.case_id or "").strip())
        object.__setattr__(
            self, "query", str(self.query or "").strip())
        if not self.case_id or not self.query:
            raise ValueError("MemoryRecallCase 缺少 case_id/query")
        for name in ("expected_ids", "forbidden_ids", "stale_ids"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip() for item in getattr(self, name)
                    if str(item).strip())),
            )
        object.__setattr__(self, "limit", max(1, int(self.limit)))


@dataclass(frozen=True)
class MemoryRecallCaseResult:
    case_id: str
    returned_ids: tuple[str, ...]
    expected_hits: tuple[str, ...]
    forbidden_hits: tuple[str, ...]
    stale_hits: tuple[str, ...]
    recall: float
    precision: float
    reciprocal_rank: float
    latency_ms: float
    token_estimate: int
    score_details: tuple[Mapping[str, object], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "returned_ids": list(self.returned_ids),
            "expected_hits": list(self.expected_hits),
            "forbidden_hits": list(self.forbidden_hits),
            "stale_hits": list(self.stale_hits),
            "recall": self.recall,
            "precision": self.precision,
            "reciprocal_rank": self.reciprocal_rank,
            "latency_ms": self.latency_ms,
            "token_estimate": self.token_estimate,
            "score_details": [dict(item) for item in self.score_details],
        }


@dataclass(frozen=True)
class MemoryRecallEvaluationReport:
    suite_version: str
    cases: tuple[MemoryRecallCaseResult, ...]
    recall: float
    precision: float
    contamination_rate: float
    stale_hit_rate: float
    mean_reciprocal_rank: float
    average_latency_ms: float
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    max_latency_ms: float
    average_token_estimate: float

    def to_dict(self) -> dict[str, object]:
        return {
            "suite_version": self.suite_version,
            "cases": [item.to_dict() for item in self.cases],
            "recall": self.recall,
            "precision": self.precision,
            "contamination_rate": self.contamination_rate,
            "stale_hit_rate": self.stale_hit_rate,
            "mean_reciprocal_rank": self.mean_reciprocal_rank,
            "average_latency_ms": self.average_latency_ms,
            "p50_latency_ms": self.p50_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "p99_latency_ms": self.p99_latency_ms,
            "max_latency_ms": self.max_latency_ms,
            "average_token_estimate": self.average_token_estimate,
        }


@dataclass(frozen=True)
class MemoryRetrievalRecommendation:
    enable_vector: bool
    enable_reranker: bool
    reason: str
    metrics: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "enable_vector": self.enable_vector,
            "enable_reranker": self.enable_reranker,
            "reason": self.reason,
            "metrics": dict(self.metrics),
        }


@dataclass(frozen=True)
class MemoryRecallEvaluationSuite:
    cases: tuple[MemoryRecallCase, ...] = ()
    version: str = "1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "cases", tuple(self.cases))
        object.__setattr__(
            self, "version", str(self.version or "1").strip())
        if not self.cases:
            raise ValueError("MemoryRecallEvaluationSuite 至少需要一个 case")

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "MemoryRecallEvaluationSuite":
        cases = raw.get("cases")
        if not isinstance(cases, list):
            raise ValueError("Recall Suite 缺少 cases")
        output: list[MemoryRecallCase] = []
        for item in cases:
            if not isinstance(item, Mapping):
                continue
            output.append(MemoryRecallCase(
                case_id=str(item.get("case_id") or ""),
                query=str(item.get("query") or ""),
                expected_ids=_strings(item.get("expected_ids")),
                forbidden_ids=_strings(item.get("forbidden_ids")),
                stale_ids=_strings(item.get("stale_ids")),
                scopes=tuple(MemoryScope(str(value)) for value in _strings(
                    item.get("scopes"))),
                origins=tuple(MemoryOrigin(str(value)) for value in _strings(
                    item.get("origins"))),
                stability_layers=tuple(
                    MemoryStabilityLayer(str(value))
                    for value in _strings(item.get("stability_layers"))
                ),
                memory_types=tuple(MemoryType(str(value)) for value in _strings(
                    item.get("memory_types"))),
                limit=int(str(item.get("limit") or 8)),
            ))
        return cls(cases=tuple(output), version=str(raw.get("version") or "1"))


def coding_agent_recall_suite(
    memory_ids: Mapping[str, str],
) -> MemoryRecallEvaluationSuite:
    """Build the default Coding Agent recall suite from logical memory IDs."""
    definitions = (
        (
            "release-verification",
            "how should I verify a release",
            "release_verification",
            ("frontend_style",),
        ),
        (
            "package-manager",
            "which package manager does this project use",
            "package_manager",
            (),
        ),
        (
            "docker-failure",
            "why did docker build fail and how was it fixed",
            "docker_failure_fix",
            ("frontend_style",),
        ),
        (
            "auth-refresh",
            "where is the auth token refreshed",
            "auth_refresh_location",
            (),
        ),
        (
            "module-ownership",
            "which module owns the payment API",
            "payment_ownership",
            (),
        ),
        (
            "user-preference",
            "what coding style do I prefer",
            "coding_style",
            (),
        ),
    )
    cases: list[MemoryRecallCase] = []
    for case_id, query, expected_key, forbidden_keys in definitions:
        expected = memory_ids.get(expected_key, "")
        if not expected:
            continue
        cases.append(MemoryRecallCase(
            case_id=case_id,
            query=query,
            expected_ids=(expected,),
            forbidden_ids=tuple(
                memory_ids[key] for key in forbidden_keys
                if memory_ids.get(key)
            ),
            limit=3,
        ))
    return MemoryRecallEvaluationSuite(
        cases=tuple(cases or (
            MemoryRecallCase(
                case_id="placeholder",
                query="coding project memory",
                expected_ids=("no-memory",),
            ),
        )),
        version="coding-agent-v1",
    )


def evaluate_memory_recall(
    store: object,
    suite: MemoryRecallEvaluationSuite | Iterable[MemoryRecallCase],
) -> MemoryRecallEvaluationReport:
    cases = (
        suite.cases
        if isinstance(suite, MemoryRecallEvaluationSuite)
        else tuple(suite)
    )
    version = (
        suite.version
        if isinstance(suite, MemoryRecallEvaluationSuite) else "inline")
    search = getattr(store, "search_explained", None)
    if not callable(search):
        raise TypeError("Memory Store 不支持 search_explained")
    results: list[MemoryRecallCaseResult] = []
    for case in cases:
        started = time.perf_counter()
        hits = tuple(search(
            case.query,
            limit=case.limit,
            scopes=case.scopes or None,
            origins=case.origins,
            stability_layers=case.stability_layers,
            memory_types=case.memory_types,
        ))
        latency_ms = (time.perf_counter() - started) * 1000.0
        ids = tuple(hit.entry.id for hit in hits)
        expected = tuple(item for item in case.expected_ids if item in ids)
        forbidden = tuple(item for item in case.forbidden_ids if item in ids)
        stale = tuple(item for item in case.stale_ids if item in ids)
        reciprocal_rank = 0.0
        for rank, item in enumerate(ids, 1):
            if item in case.expected_ids:
                reciprocal_rank = 1.0 / rank
                break
        token_estimate = sum(
            _token_estimate(hit.entry.text) for hit in hits)
        results.append(MemoryRecallCaseResult(
            case_id=case.case_id,
            returned_ids=ids,
            expected_hits=expected,
            forbidden_hits=forbidden,
            stale_hits=stale,
            recall=(
                len(expected) / len(case.expected_ids)
                if case.expected_ids else 1.0),
            precision=(len(expected) / len(ids) if ids else 0.0),
            reciprocal_rank=reciprocal_rank,
            latency_ms=latency_ms,
            token_estimate=token_estimate,
            score_details=tuple(hit.score.to_dict() for hit in hits),
        ))
    count = len(results)
    returned_total = sum(len(item.returned_ids) for item in results)
    latencies = tuple(item.latency_ms for item in results)
    return MemoryRecallEvaluationReport(
        suite_version=version,
        cases=tuple(results),
        recall=sum(item.recall for item in results) / count if count else 0.0,
        precision=(
            sum(item.precision for item in results) / count
            if count else 0.0),
        contamination_rate=(
            sum(len(item.forbidden_hits) for item in results)
            / returned_total if returned_total else 0.0),
        stale_hit_rate=(
            sum(len(item.stale_hits) for item in results)
            / returned_total if returned_total else 0.0),
        mean_reciprocal_rank=(
            sum(item.reciprocal_rank for item in results) / count
            if count else 0.0),
        average_latency_ms=(
            sum(latencies) / count
            if count else 0.0),
        p50_latency_ms=_percentile(latencies, 0.50),
        p95_latency_ms=_percentile(latencies, 0.95),
        p99_latency_ms=_percentile(latencies, 0.99),
        max_latency_ms=round(max(latencies, default=0.0), 4),
        average_token_estimate=(
            sum(item.token_estimate for item in results) / count
            if count else 0.0),
    )


def recommend_memory_retrieval(
    report: MemoryRecallEvaluationReport,
    *,
    minimum_recall: float = 0.8,
    minimum_precision: float = 0.7,
    maximum_contamination: float = 0.05,
) -> MemoryRetrievalRecommendation:
    enable_vector = report.recall < max(0.0, float(minimum_recall))
    enable_reranker = (
        report.precision < max(0.0, float(minimum_precision))
        or report.contamination_rate
        > max(0.0, float(maximum_contamination))
    )
    reasons: list[str] = []
    if enable_vector:
        reasons.append("recall_below_threshold")
    if enable_reranker:
        reasons.append("precision_or_contamination_below_threshold")
    return MemoryRetrievalRecommendation(
        enable_vector=enable_vector,
        enable_reranker=enable_reranker,
        reason=", ".join(reasons) or "current_hybrid_recall_sufficient",
        metrics={
            "recall": report.recall,
            "precision": report.precision,
            "contamination_rate": report.contamination_rate,
            "average_latency_ms": report.average_latency_ms,
            "p95_latency_ms": report.p95_latency_ms,
            "p99_latency_ms": report.p99_latency_ms,
        },
    )


def _strings(value: object) -> tuple[str, ...]:
    values: tuple[object, ...]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


def _token_estimate(text: str) -> int:
    return max(1, (len(str(text or "")) + 3) // 4)


def _percentile(values: Sequence[float], percent: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(max(0.0, float(item)) for item in values)
    index = max(
        0,
        min(
            len(ordered) - 1,
            int(round((len(ordered) - 1) * percent)),
        ),
    )
    return round(ordered[index], 3)


__all__ = [
    "MemoryRecallCase",
    "MemoryRecallCaseResult",
    "MemoryRecallEvaluationReport",
    "MemoryRecallEvaluationSuite",
    "MemoryRetrievalRecommendation",
    "coding_agent_recall_suite",
    "evaluate_memory_recall",
    "recommend_memory_retrieval",
]
