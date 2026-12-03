"""Versioned scorer registry for step, trajectory and outcome evaluation."""

from __future__ import annotations

import hashlib
import inspect
import json
import marshal
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Mapping

from krelcode.contracts.evaluation_control import EvaluationLayer, ScorerDefinition
from krelcode.contracts.evaluation_scores import ScoreRecord


@dataclass(frozen=True)
class ScorerSample:
    sample_id: str
    layer: EvaluationLayer | str
    input: Mapping[str, object]
    expected: Mapping[str, object] = field(default_factory=dict)
    trace_id: str = ""
    span_id: str = ""
    task_id: str = ""
    evidence: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "layer", EvaluationLayer(self.layer))
        object.__setattr__(
            self, "input", _freeze_mapping(self.input))
        object.__setattr__(
            self, "expected", _freeze_mapping(self.expected))
        object.__setattr__(
            self, "evidence", tuple(str(item) for item in self.evidence))


ScorerCallable = Callable[[ScorerSample], ScoreRecord | Awaitable[ScoreRecord]]


@dataclass(frozen=True)
class RegisteredScorer:
    definition: ScorerDefinition
    scorer: ScorerCallable


class ScorerRegistry:
    def __init__(self) -> None:
        self._scorers: dict[tuple[str, str], RegisteredScorer] = {}

    def register(
        self,
        definition: ScorerDefinition,
        scorer: ScorerCallable,
    ) -> None:
        if not definition.code_artifact_digest:
            definition = replace(
                definition,
                code_artifact_digest=scorer_code_digest(scorer),
            )
        self._scorers[(definition.scorer_id, definition.version)] = (
            RegisteredScorer(definition, scorer))

    def get(
        self,
        scorer_id: str,
        version: str,
    ) -> RegisteredScorer:
        try:
            return self._scorers[(scorer_id, version)]
        except KeyError as exc:
            raise KeyError(f"未知 Scorer: {scorer_id}@{version}") from exc

    def definitions(
        self,
        layer: EvaluationLayer | str | None = None,
    ) -> tuple[ScorerDefinition, ...]:
        selected_layer = EvaluationLayer(layer) if layer is not None else None
        return tuple(sorted(
            (
                item.definition for item in self._scorers.values()
                if selected_layer is None
                or item.definition.layer is selected_layer
            ),
            key=lambda item: (item.scorer_id, item.version),
        ))

    @property
    def registry_hash(self) -> str:
        return _hash([
            {
                "definition": item.digest,
                "scorer_id": item.scorer_id,
                "version": item.version,
                "code_artifact_digest": item.code_artifact_digest,
            }
            for item in self.definitions()
        ])

    async def evaluate(
        self,
        scorer_id: str,
        version: str,
        sample: ScorerSample,
    ) -> ScoreRecord:
        registered = self.get(scorer_id, version)
        if registered.definition.layer is not EvaluationLayer(sample.layer):
            raise ValueError("Scorer layer 与 sample layer 不一致")
        result = registered.scorer(sample)
        if hasattr(result, "__await__"):
            result = await result
        if not isinstance(result, ScoreRecord):
            raise TypeError("Scorer 必须返回 ScoreRecord")
        return result


def scorer_code_digest(scorer: ScorerCallable) -> str:
    """Stable digest of scorer implementation, separate from its metadata."""
    try:
        source = inspect.getsource(scorer)
    except (OSError, TypeError):
        source = ""
    if source:
        return hashlib.sha256(source.encode("utf-8")).hexdigest()
    target = scorer
    code = getattr(target, "__code__", None)
    if code is None:
        call = getattr(type(target), "__call__", None)
        code = getattr(call, "__code__", None)
    if code is not None:
        return hashlib.sha256(marshal.dumps(code)).hexdigest()
    return hashlib.sha256(
        f"{type(target).__module__}.{type(target).__qualname__}".encode()
    ).hexdigest()


def _freeze_mapping(
    value: Mapping[str, object],
) -> Mapping[str, object]:
    from types import MappingProxyType

    return MappingProxyType(dict(value))


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "RegisteredScorer",
    "ScorerCallable",
    "ScorerRegistry",
    "ScorerSample",
    "scorer_code_digest",
]
