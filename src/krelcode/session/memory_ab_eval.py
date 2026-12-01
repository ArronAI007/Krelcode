"""Coding-agent A/B evaluation for governed long-term memory."""

from __future__ import annotations

import inspect
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Sequence, Union

from ..contracts.memory_governance import MemoryAccessGrant
from .memory_models import MemoryEntry, MemoryScope


@dataclass(frozen=True)
class MemoryABTaskCase:
    case_id: str
    prompt: str
    expected_terms: tuple[str, ...] = ()
    forbidden_terms: tuple[str, ...] = ()
    expected_memory_ids: tuple[str, ...] = ()
    scopes: tuple[MemoryScope | str, ...] = ()
    limit: int = 5

    def __post_init__(self) -> None:
        object.__setattr__(self, "case_id", str(self.case_id or "").strip())
        object.__setattr__(self, "prompt", str(self.prompt or "").strip())
        if not self.case_id or not self.prompt:
            raise ValueError("MemoryABTaskCase 缺少 case_id/prompt")
        object.__setattr__(
            self, "expected_terms", _strings(self.expected_terms))
        object.__setattr__(
            self, "forbidden_terms", _strings(self.forbidden_terms))
        object.__setattr__(
            self, "expected_memory_ids",
            _strings(self.expected_memory_ids))
        object.__setattr__(
            self, "scopes", _strings(self.scopes))
        object.__setattr__(self, "limit", max(1, int(self.limit)))


@dataclass(frozen=True)
class MemoryABObservation:
    answer: str = ""
    success: bool | None = None
    tool_calls: int = 0
    latency_ms: float = 0.0
    token_estimate: int = 0
    error: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "answer", str(self.answer or ""))
        object.__setattr__(
            self, "tool_calls", max(0, int(self.tool_calls or 0)))
        object.__setattr__(
            self, "latency_ms", max(0.0, float(self.latency_ms or 0.0)))
        object.__setattr__(
            self,
            "token_estimate",
            max(0, int(self.token_estimate or 0)),
        )
        object.__setattr__(self, "error", str(self.error or ""))


MemoryABExecutor = Callable[
    [MemoryABTaskCase, Sequence[MemoryEntry]],
    Union[MemoryABObservation, str, Awaitable[MemoryABObservation | str]],
]


@dataclass(frozen=True)
class MemoryABVariantResult:
    case_id: str
    memory_enabled: bool
    success: bool
    forbidden_hits: tuple[str, ...] = ()
    memory_ids: tuple[str, ...] = ()
    expected_hits: tuple[str, ...] = ()
    tool_calls: int = 0
    latency_ms: float = 0.0
    token_estimate: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "memory_enabled": self.memory_enabled,
            "success": self.success,
            "forbidden_hits": list(self.forbidden_hits),
            "memory_ids": list(self.memory_ids),
            "expected_hits": list(self.expected_hits),
            "tool_calls": self.tool_calls,
            "latency_ms": self.latency_ms,
            "token_estimate": self.token_estimate,
            "error": self.error,
        }


@dataclass(frozen=True)
class MemoryABComparisonReport:
    suite_version: str
    cases: tuple[MemoryABVariantResult, ...]
    baseline_success_rate: float
    memory_success_rate: float
    task_uplift_points: float
    contamination_rate: float
    retrieval_recall: float
    baseline_average_tokens: float
    memory_average_tokens: float
    baseline_average_tool_calls: float
    memory_average_tool_calls: float
    baseline_p95_latency_ms: float
    memory_p95_latency_ms: float
    baseline_p99_latency_ms: float
    memory_p99_latency_ms: float

    def to_dict(self) -> dict[str, object]:
        return {
            "suite_version": self.suite_version,
            "cases": [item.to_dict() for item in self.cases],
            "baseline_success_rate": self.baseline_success_rate,
            "memory_success_rate": self.memory_success_rate,
            "task_uplift_points": self.task_uplift_points,
            "contamination_rate": self.contamination_rate,
            "retrieval_recall": self.retrieval_recall,
            "baseline_average_tokens": self.baseline_average_tokens,
            "memory_average_tokens": self.memory_average_tokens,
            "baseline_average_tool_calls": self.baseline_average_tool_calls,
            "memory_average_tool_calls": self.memory_average_tool_calls,
            "baseline_p95_latency_ms": self.baseline_p95_latency_ms,
            "memory_p95_latency_ms": self.memory_p95_latency_ms,
            "baseline_p99_latency_ms": self.baseline_p99_latency_ms,
            "memory_p99_latency_ms": self.memory_p99_latency_ms,
        }

    def write(self, path: Path) -> Path:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp = destination.with_name(
            f".{destination.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text(
                json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temp.replace(destination)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        return destination


async def evaluate_memory_ab(
    store: object,
    cases: Sequence[MemoryABTaskCase],
    executor: MemoryABExecutor,
    *,
    suite_version: str = "coding-agent-v1",
    memory_access: MemoryAccessGrant | None = None,
    principal_id: str = "",
    tenant_id: str = "",
    organization_id: str = "",
    project_id: str = "",
    session_id: str = "",
    task_id: str = "",
) -> MemoryABComparisonReport:
    results: list[MemoryABVariantResult] = []
    expected_total = 0
    expected_hits_total = 0
    for case in cases:
        baseline = await _execute(
            executor, case, (), memory_enabled=False)
        results.append(_score_case(
            case, baseline, memory_enabled=False, memory_ids=()))

        search = getattr(store, "search", None)
        if not callable(search):
            raise TypeError("Memory A/B store 不支持 search")
        retrieval_started = time.perf_counter()
        memories = tuple(search(
            case.prompt,
            limit=case.limit,
            scopes=case.scopes or None,
            principal_id=principal_id,
            tenant_id=tenant_id,
            organization_id=organization_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            memory_access=memory_access,
        ))
        retrieval_ms = (time.perf_counter() - retrieval_started) * 1000.0
        memory_result = await _execute(
            executor, case, memories, memory_enabled=True)
        scored = _score_case(
            case,
            memory_result,
            memory_enabled=True,
            memory_ids=tuple(entry.id for entry in memories),
        )
        if retrieval_ms:
            scored = _with_latency(
                scored, scored.latency_ms + retrieval_ms)
        results.append(scored)
        expected_total += len(case.expected_memory_ids)
        expected_hits_total += len(scored.expected_hits)

    baseline_results = [
        item for item in results if not item.memory_enabled]
    memory_results = [item for item in results if item.memory_enabled]
    baseline_success = _rate(baseline_results, "success")
    memory_success = _rate(memory_results, "success")
    returned = sum(len(item.memory_ids) for item in memory_results)
    contamination = (
        sum(len(item.forbidden_hits) for item in memory_results)
        / returned if returned else 0.0
    )
    return MemoryABComparisonReport(
        suite_version=suite_version,
        cases=tuple(results),
        baseline_success_rate=baseline_success,
        memory_success_rate=memory_success,
        task_uplift_points=round((memory_success - baseline_success) * 100, 2),
        contamination_rate=round(contamination, 4),
        retrieval_recall=round(
            expected_hits_total / expected_total
            if expected_total else 1.0,
            4,
        ),
        baseline_average_tokens=_average(
            [item.token_estimate for item in baseline_results]),
        memory_average_tokens=_average(
            [item.token_estimate for item in memory_results]),
        baseline_average_tool_calls=_average(
            [item.tool_calls for item in baseline_results]),
        memory_average_tool_calls=_average(
            [item.tool_calls for item in memory_results]),
        baseline_p95_latency_ms=_percentile(
            [item.latency_ms for item in baseline_results], 0.95),
        memory_p95_latency_ms=_percentile(
            [item.latency_ms for item in memory_results], 0.95),
        baseline_p99_latency_ms=_percentile(
            [item.latency_ms for item in baseline_results], 0.99),
        memory_p99_latency_ms=_percentile(
            [item.latency_ms for item in memory_results], 0.99),
    )


def coding_agent_memory_ab_suite(
    memory_ids: Mapping[str, str],
) -> tuple[MemoryABTaskCase, ...]:
    definitions = (
        (
            "test-command",
            "Which command should I run to verify this project?",
            "test_command",
            ("pytest",),
            (),
        ),
        (
            "package-manager",
            "Which package manager does this repository use?",
            "package_manager",
            ("uv",),
            ("npm",),
        ),
        (
            "architecture",
            "What architecture constraint should this feature follow?",
            "architecture",
            ("event bus",),
            (),
        ),
        (
            "prior-failure",
            "How was the previous migration failure fixed?",
            "failure_fix",
            ("transaction",),
            ("delete the database",),
        ),
        (
            "coding-preference",
            "What code style does the user prefer?",
            "coding_style",
            ("small functions",),
            (),
        ),
        (
            "stale-api",
            "Which API should new code use instead of the old client?",
            "current_api",
            ("async client",),
            ("old client",),
        ),
    )
    cases: list[MemoryABTaskCase] = []
    for case_id, prompt, memory_key, expected, forbidden in definitions:
        memory_id = memory_ids.get(memory_key, "")
        if not memory_id:
            continue
        cases.append(MemoryABTaskCase(
            case_id=case_id,
            prompt=prompt,
            expected_terms=expected,
            forbidden_terms=forbidden,
            expected_memory_ids=(memory_id,),
        ))
    return tuple(cases)


async def _execute(
    executor: MemoryABExecutor,
    case: MemoryABTaskCase,
    memories: Sequence[MemoryEntry],
    *,
    memory_enabled: bool,
) -> MemoryABObservation:
    started = time.perf_counter()
    try:
        value = executor(case, memories)
        if inspect.isawaitable(value):
            value = await value
        if isinstance(value, MemoryABObservation):
            observation = value
        else:
            observation = MemoryABObservation(answer=str(value or ""))
    except Exception as exc:
        observation = MemoryABObservation(
            answer="",
            success=False,
            error=f"{type(exc).__name__}: {exc}",
        )
    elapsed = (time.perf_counter() - started) * 1000.0
    return MemoryABObservation(
        answer=observation.answer,
        success=observation.success,
        tool_calls=observation.tool_calls,
        latency_ms=max(observation.latency_ms, elapsed),
        token_estimate=(
            observation.token_estimate
            or max(1, (len(observation.answer) + 3) // 4)
        ),
        error=observation.error,
    )


def _score_case(
    case: MemoryABTaskCase,
    observation: MemoryABObservation,
    *,
    memory_enabled: bool,
    memory_ids: tuple[str, ...],
) -> MemoryABVariantResult:
    answer = observation.answer.casefold()
    forbidden_hits = tuple(
        term for term in case.forbidden_terms
        if term.casefold() in answer
    )
    expected_hits = tuple(
        memory_id for memory_id in case.expected_memory_ids
        if memory_id in memory_ids
    )
    inferred_success = (
        all(term.casefold() in answer for term in case.expected_terms)
        and not forbidden_hits
        and not observation.error
    )
    return MemoryABVariantResult(
        case_id=case.case_id,
        memory_enabled=memory_enabled,
        success=(
            bool(observation.success)
            if observation.success is not None else inferred_success
        ),
        forbidden_hits=forbidden_hits,
        memory_ids=memory_ids,
        expected_hits=expected_hits,
        tool_calls=observation.tool_calls,
        latency_ms=observation.latency_ms,
        token_estimate=observation.token_estimate,
        error=observation.error,
    )


def _with_latency(
    result: MemoryABVariantResult,
    latency_ms: float,
) -> MemoryABVariantResult:
    return MemoryABVariantResult(
        case_id=result.case_id,
        memory_enabled=result.memory_enabled,
        success=result.success,
        forbidden_hits=result.forbidden_hits,
        memory_ids=result.memory_ids,
        expected_hits=result.expected_hits,
        tool_calls=result.tool_calls,
        latency_ms=max(0.0, latency_ms),
        token_estimate=result.token_estimate,
        error=result.error,
    )


def _strings(value: object) -> tuple[str, ...]:
    values: Sequence[object]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values
        if (text := str(item).strip())
    ))


def _rate(results: Sequence[MemoryABVariantResult], name: str) -> float:
    if not results:
        return 0.0
    return sum(
        1 for item in results if bool(getattr(item, name))) / len(results)


def _average(values: Sequence[float | int]) -> float:
    return round(
        sum(float(item) for item in values) / len(values)
        if values else 0.0,
        3,
    )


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
    "MemoryABComparisonReport",
    "MemoryABExecutor",
    "MemoryABObservation",
    "MemoryABTaskCase",
    "MemoryABVariantResult",
    "coding_agent_memory_ab_suite",
    "evaluate_memory_ab",
]
