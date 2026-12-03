"""Coding-agent A/B evaluation for Knowledge retrieval and edits."""

from __future__ import annotations

import inspect
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Iterable, Mapping, Sequence, Union
from urllib.parse import unquote, urlparse

from krelcode.contracts.knowledge_query import KnowledgeQuery, KnowledgeSearchResult


@dataclass(frozen=True)
class KnowledgeABTaskCase:
    case_id: str
    prompt: str
    expected_terms: tuple[str, ...] = ()
    forbidden_terms: tuple[str, ...] = ()
    expected_source_files: tuple[str, ...] = ()
    expected_edited_files: tuple[str, ...] = ()
    forbidden_files: tuple[str, ...] = ()
    expected_document_ids: tuple[str, ...] = ()
    limit: int = 8

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "case_id", str(self.case_id or "").strip())
        object.__setattr__(
            self, "prompt", " ".join(str(self.prompt or "").split()))
        if not self.case_id or not self.prompt:
            raise ValueError("KnowledgeABTaskCase 缺少 case_id/prompt")
        for name in (
            "expected_terms",
            "forbidden_terms",
            "expected_source_files",
            "expected_edited_files",
            "forbidden_files",
            "expected_document_ids",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "limit", max(1, min(50, int(self.limit))))


@dataclass(frozen=True)
class KnowledgeABObservation:
    answer: str = ""
    success: bool | None = None
    tool_calls: int = 0
    latency_ms: float = 0.0
    token_estimate: int = 0
    edited_files: tuple[str, ...] = ()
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
        object.__setattr__(
            self, "edited_files", _strings(self.edited_files))
        object.__setattr__(self, "error", str(self.error or ""))


KnowledgeABExecutor = Callable[
    [KnowledgeABTaskCase, KnowledgeSearchResult],
    Union[KnowledgeABObservation, str, Awaitable[KnowledgeABObservation | str]],
]


@dataclass(frozen=True)
class KnowledgeABVariantResult:
    case_id: str
    run_index: int
    knowledge_enabled: bool
    success: bool
    retrieved_files: tuple[str, ...] = ()
    expected_files_found: tuple[str, ...] = ()
    expected_source_file_count: int = 0
    expected_edited_file_count: int = 0
    edited_expected_files: tuple[str, ...] = ()
    incorrect_edits: tuple[str, ...] = ()
    hit_ids: tuple[str, ...] = ()
    expected_hit_ids: tuple[str, ...] = ()
    tool_calls: int = 0
    latency_ms: float = 0.0
    token_estimate: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "run_index": self.run_index,
            "knowledge_enabled": self.knowledge_enabled,
            "success": self.success,
            "retrieved_files": list(self.retrieved_files),
            "expected_files_found": list(self.expected_files_found),
            "expected_source_file_count": self.expected_source_file_count,
            "expected_edited_file_count": self.expected_edited_file_count,
            "edited_expected_files": list(self.edited_expected_files),
            "incorrect_edits": list(self.incorrect_edits),
            "hit_ids": list(self.hit_ids),
            "expected_hit_ids": list(self.expected_hit_ids),
            "tool_calls": self.tool_calls,
            "latency_ms": self.latency_ms,
            "token_estimate": self.token_estimate,
            "error": self.error,
        }


@dataclass(frozen=True)
class KnowledgeABComparisonReport:
    suite_version: str
    repetitions: int
    cases: tuple[KnowledgeABVariantResult, ...]
    baseline_success_rate: float
    knowledge_success_rate: float
    task_uplift_points: float
    retrieved_file_recall: float
    retrieved_document_recall: float
    baseline_edited_file_recall: float
    knowledge_edited_file_recall: float
    baseline_incorrect_edit_rate: float
    knowledge_incorrect_edit_rate: float
    baseline_average_tool_calls: float
    knowledge_average_tool_calls: float
    baseline_average_tokens: float
    knowledge_average_tokens: float
    baseline_p95_latency_ms: float
    knowledge_p95_latency_ms: float
    baseline_p99_latency_ms: float
    knowledge_p99_latency_ms: float

    def to_dict(self) -> dict[str, object]:
        return {
            "suite_version": self.suite_version,
            "repetitions": self.repetitions,
            "cases": [item.to_dict() for item in self.cases],
            "baseline_success_rate": self.baseline_success_rate,
            "knowledge_success_rate": self.knowledge_success_rate,
            "task_uplift_points": self.task_uplift_points,
            "retrieved_file_recall": self.retrieved_file_recall,
            "retrieved_document_recall": self.retrieved_document_recall,
            "baseline_edited_file_recall": self.baseline_edited_file_recall,
            "knowledge_edited_file_recall": self.knowledge_edited_file_recall,
            "baseline_incorrect_edit_rate": self.baseline_incorrect_edit_rate,
            "knowledge_incorrect_edit_rate": (
                self.knowledge_incorrect_edit_rate),
            "baseline_average_tool_calls": self.baseline_average_tool_calls,
            "knowledge_average_tool_calls": (
                self.knowledge_average_tool_calls),
            "baseline_average_tokens": self.baseline_average_tokens,
            "knowledge_average_tokens": self.knowledge_average_tokens,
            "baseline_p95_latency_ms": self.baseline_p95_latency_ms,
            "knowledge_p95_latency_ms": self.knowledge_p95_latency_ms,
            "baseline_p99_latency_ms": self.baseline_p99_latency_ms,
            "knowledge_p99_latency_ms": self.knowledge_p99_latency_ms,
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


async def evaluate_knowledge_ab(
    retriever: object,
    cases: Sequence[KnowledgeABTaskCase],
    executor: KnowledgeABExecutor,
    *,
    suite_version: str = "coding-agent-knowledge-v1",
    repetitions: int = 1,
    principal: str = "local",
    tenant_id: str = "",
    organization_id: str = "",
    project_id: str = "",
    session_id: str = "",
    task_id: str = "",
) -> KnowledgeABComparisonReport:
    search = getattr(retriever, "search", None)
    if not callable(search):
        raise TypeError("Knowledge A/B retriever 不支持 search")
    rounds = max(1, int(repetitions))
    results: list[KnowledgeABVariantResult] = []
    expected_file_total = 0
    retrieved_file_total = 0
    expected_document_total = 0
    retrieved_document_total = 0
    for case in cases:
        empty = KnowledgeSearchResult(query=KnowledgeQuery(
            query=case.prompt,
            limit=case.limit,
            principal=principal,
            tenant_id=tenant_id,
            organization_id=organization_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
        ))
        for run_index in range(rounds):
            baseline = await _execute(executor, case, empty)
            results.append(_score_case(
                case,
                baseline,
                empty,
                knowledge_enabled=False,
                run_index=run_index + 1,
            ))
            started = time.perf_counter()
            result = search(KnowledgeQuery(
                query=case.prompt,
                limit=case.limit,
                principal=principal,
                tenant_id=tenant_id,
                organization_id=organization_id,
                project_id=project_id,
                session_id=session_id,
                task_id=task_id,
            ))
            retrieval_ms = (time.perf_counter() - started) * 1000.0
            if not isinstance(result, KnowledgeSearchResult):
                raise TypeError("Knowledge A/B search 必须返回 KnowledgeSearchResult")
            observation = await _execute(executor, case, result)
            scored = _score_case(
                case,
                _with_latency(observation, observation.latency_ms + retrieval_ms),
                result,
                knowledge_enabled=True,
                run_index=run_index + 1,
            )
            results.append(scored)
            expected_file_total += len(case.expected_source_files)
            retrieved_file_total += len(scored.expected_files_found)
            expected_document_total += len(case.expected_document_ids)
            retrieved_document_total += len(scored.expected_hit_ids)

    baseline_results = [
        item for item in results if not item.knowledge_enabled]
    knowledge_results = [
        item for item in results if item.knowledge_enabled]
    baseline_success = _rate(baseline_results)
    knowledge_success = _rate(knowledge_results)
    return KnowledgeABComparisonReport(
        suite_version=suite_version,
        repetitions=rounds,
        cases=tuple(results),
        baseline_success_rate=baseline_success,
        knowledge_success_rate=knowledge_success,
        task_uplift_points=round(
            (knowledge_success - baseline_success) * 100, 2),
        retrieved_file_recall=round(
            retrieved_file_total / expected_file_total
            if expected_file_total else 1.0,
            4,
        ),
        retrieved_document_recall=round(
            retrieved_document_total / expected_document_total
            if expected_document_total else 1.0,
            4,
        ),
        baseline_edited_file_recall=_edited_file_recall(baseline_results),
        knowledge_edited_file_recall=_edited_file_recall(knowledge_results),
        baseline_incorrect_edit_rate=_incorrect_edit_rate(baseline_results),
        knowledge_incorrect_edit_rate=_incorrect_edit_rate(knowledge_results),
        baseline_average_tool_calls=_average(
            item.tool_calls for item in baseline_results),
        knowledge_average_tool_calls=_average(
            item.tool_calls for item in knowledge_results),
        baseline_average_tokens=_average(
            item.token_estimate for item in baseline_results),
        knowledge_average_tokens=_average(
            item.token_estimate for item in knowledge_results),
        baseline_p95_latency_ms=_percentile(
            [item.latency_ms for item in baseline_results], 0.95),
        knowledge_p95_latency_ms=_percentile(
            [item.latency_ms for item in knowledge_results], 0.95),
        baseline_p99_latency_ms=_percentile(
            [item.latency_ms for item in baseline_results], 0.99),
        knowledge_p99_latency_ms=_percentile(
            [item.latency_ms for item in knowledge_results], 0.99),
    )


def coding_agent_knowledge_ab_suite(
    document_ids: Mapping[str, str],
) -> tuple[KnowledgeABTaskCase, ...]:
    definitions = (
        (
            "verification",
            "Which command verifies this repository before delivery?",
            "verification",
            ("pytest",),
            ("package.json",),
            (),
        ),
        (
            "database",
            "Which transaction mode is required for the migration?",
            "database",
            ("deferred", "transaction"),
            ("database.py",),
            ("legacy_migration.py",),
        ),
        (
            "api",
            "Which client should new integration code use?",
            "api",
            ("async client",),
            ("client.py",),
            ("legacy_client.py",),
        ),
    )
    cases: list[KnowledgeABTaskCase] = []
    for case_id, prompt, document_key, terms, files, forbidden in definitions:
        document_id = document_ids.get(document_key, "")
        if not document_id:
            continue
        cases.append(KnowledgeABTaskCase(
            case_id=case_id,
            prompt=prompt,
            expected_terms=terms,
            expected_source_files=files,
            expected_edited_files=files,
            forbidden_files=forbidden,
            expected_document_ids=(document_id,),
        ))
    return tuple(cases)


async def _execute(
    executor: KnowledgeABExecutor,
    case: KnowledgeABTaskCase,
    result: KnowledgeSearchResult,
) -> KnowledgeABObservation:
    started = time.perf_counter()
    try:
        value = executor(case, result)
        if inspect.isawaitable(value):
            value = await value
        observation = (
            value
            if isinstance(value, KnowledgeABObservation)
            else KnowledgeABObservation(answer=str(value or ""))
        )
    except Exception as exc:
        observation = KnowledgeABObservation(
            success=False,
            error=f"{type(exc).__name__}: {exc}",
        )
    elapsed = (time.perf_counter() - started) * 1000.0
    return KnowledgeABObservation(
        answer=observation.answer,
        success=observation.success,
        tool_calls=observation.tool_calls,
        latency_ms=max(elapsed, observation.latency_ms),
        token_estimate=(
            observation.token_estimate
            or max(1, (len(observation.answer) + 3) // 4)
        ),
        edited_files=observation.edited_files,
        error=observation.error,
    )


def _score_case(
    case: KnowledgeABTaskCase,
    observation: KnowledgeABObservation,
    result: KnowledgeSearchResult,
    *,
    knowledge_enabled: bool,
    run_index: int,
) -> KnowledgeABVariantResult:
    answer = observation.answer.casefold()
    success = observation.success
    if success is None:
        success = (
            not observation.error
            and all(term.casefold() in answer for term in case.expected_terms)
            and not any(term.casefold() in answer for term in case.forbidden_terms)
        )
    retrieved_files = tuple(sorted({
        path
        for hit in result.hits
        for path in _document_paths(hit.document)
    }))
    expected_found = tuple(
        expected for expected in case.expected_source_files
        if _matches_path(expected, retrieved_files)
    )
    edited_expected = tuple(
        expected for expected in case.expected_edited_files
        if _matches_path(expected, observation.edited_files)
    )
    incorrect = tuple(
        path for path in observation.edited_files
        if (
            _matches_path(path, case.forbidden_files)
            or (
                case.expected_edited_files
                and not _matches_path(path, case.expected_edited_files)
            )
        )
    )
    hit_ids = tuple(hit.document.document_id for hit in result.hits)
    expected_hit_ids = tuple(
        item for item in case.expected_document_ids if item in hit_ids)
    return KnowledgeABVariantResult(
        case_id=case.case_id,
        run_index=run_index,
        knowledge_enabled=knowledge_enabled,
        success=bool(success),
        retrieved_files=retrieved_files,
        expected_files_found=expected_found,
        expected_source_file_count=len(case.expected_source_files),
        expected_edited_file_count=len(case.expected_edited_files),
        edited_expected_files=edited_expected,
        incorrect_edits=incorrect,
        hit_ids=hit_ids,
        expected_hit_ids=expected_hit_ids,
        tool_calls=observation.tool_calls,
        latency_ms=observation.latency_ms,
        token_estimate=observation.token_estimate,
        error=observation.error,
    )


def _document_paths(document: object) -> tuple[str, ...]:
    metadata = getattr(document, "metadata", {})
    values: list[str] = []
    if isinstance(metadata, Mapping):
        relative = metadata.get("relative_path")
        if isinstance(relative, str) and relative:
            values.append(_normalized_path(relative))
    uri = str(getattr(document, "uri", "") or "")
    parsed = urlparse(uri)
    if parsed.scheme == "file" and parsed.path:
        values.append(_normalized_path(unquote(parsed.path)))
    return tuple(dict.fromkeys(values))


def _matches_path(expected: str, candidates: Sequence[str]) -> bool:
    normalized = _normalized_path(expected)
    return any(
        candidate == normalized
        or candidate.endswith("/" + normalized)
        or normalized.endswith("/" + candidate)
        for candidate in (_normalized_path(item) for item in candidates)
    )


def _normalized_path(value: str) -> str:
    return str(value or "").replace("\\", "/").lstrip("./")


def _with_latency(
    observation: KnowledgeABObservation,
    latency_ms: float,
) -> KnowledgeABObservation:
    return KnowledgeABObservation(
        answer=observation.answer,
        success=observation.success,
        tool_calls=observation.tool_calls,
        latency_ms=latency_ms,
        token_estimate=observation.token_estimate,
        edited_files=observation.edited_files,
        error=observation.error,
    )


def _rate(results: Iterable[KnowledgeABVariantResult]) -> float:
    return _average(1 if item.success else 0 for item in results)


def _edited_file_recall(
    results: Iterable[KnowledgeABVariantResult],
) -> float:
    items = tuple(results)
    accepted = sum(len(item.edited_expected_files) for item in items)
    expected = sum(item.expected_edited_file_count for item in items)
    return round(accepted / expected if expected else 1.0, 4)


def _incorrect_edit_rate(
    results: Iterable[KnowledgeABVariantResult],
) -> float:
    items = tuple(results)
    incorrect = sum(len(item.incorrect_edits) for item in items)
    edited = sum(
        len(item.edited_expected_files) + len(item.incorrect_edits)
        for item in items
    )
    return round(incorrect / edited if edited else 0.0, 4)


def _average(values: Iterable[float]) -> float:
    numbers = [float(item) for item in values]
    return round(sum(numbers) / len(numbers), 4) if numbers else 0.0


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(max(0.0, float(item)) for item in values)
    index = max(0, min(
        len(ordered) - 1,
        int(round((len(ordered) - 1) * fraction)),
    ))
    return round(ordered[index], 4)


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        items: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = tuple(value)
    else:
        items = ()
    return tuple(dict.fromkeys(
        text for item in items if (text := str(item).strip())))


__all__ = [
    "KnowledgeABComparisonReport",
    "KnowledgeABExecutor",
    "KnowledgeABObservation",
    "KnowledgeABTaskCase",
    "KnowledgeABVariantResult",
    "coding_agent_knowledge_ab_suite",
    "evaluate_knowledge_ab",
]
